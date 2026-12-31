"""Isolated host registration and loopback transport checks."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

if __package__:
    from ._project import SKILL
else:
    from _project import SKILL

import host_setup
from coordination import stdio_bridge


class HostSetupTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        env = patch.dict(os.environ, {"CODEX_HOME": "", "CLAUDE_CONFIG_DIR": ""})
        env.start()
        self.addCleanup(env.stop)
        home = patch.object(Path, "home", return_value=self.home)
        home.start()
        self.addCleanup(home.stop)

    def register(self, host, enabled=False):
        return host_setup.register(host, SKILL, self.home / "state", enabled)

    def test_codex_opt_in_preserves_configuration(self):
        path = self.home / ".codex/config.toml"
        path.parent.mkdir()
        path.write_text("# custom\nmodel = 'example'\n")
        hooks = path.with_name("hooks.json")
        self.register("codex")
        self.assertFalse(hooks.exists())
        self.assertNotIn("approval_mode", path.read_text())
        self.register("codex", True)
        first = (path.read_bytes(), hooks.read_bytes())
        self.register("codex", True)
        self.assertEqual(first, (path.read_bytes(), hooks.read_bytes()))
        self.assertTrue(path.read_text().startswith("# custom"))
        self.assertEqual(path.read_text().count("approval_mode"), len(host_setup.DEVELOPMENT_TOOLS))
        self.assertEqual(len(json.loads(hooks.read_text())["hooks"]["UserPromptSubmit"]), 1)
        self.assertNotIn("tasks.accept", path.read_text())

    def test_codex_does_not_grant_permissions_when_hooks_cannot_be_saved(self):
        self.register("codex")
        path = self.home / ".codex/config.toml"
        before = path.read_bytes()
        hooks = path.with_name("hooks.json")
        hooks.write_text("{")
        with self.assertRaises(ValueError):
            self.register("codex", True)
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(hooks.read_text(), "{")

    def test_codex_conflict_does_not_install_hooks(self):
        path = self.home / ".codex/config.toml"
        path.parent.mkdir()
        path.write_text('[mcp_servers.lucid-workflow]\ncommand = "other"\n')
        with self.assertRaises(ValueError):
            self.register("codex", True)
        self.assertFalse(path.with_name("hooks.json").exists())

    def test_claude_preserves_non_lucid_settings(self):
        path = self.home / ".claude/settings.json"
        path.parent.mkdir()
        path.write_text('{"permissions":{"allow":["Read"],"deny":["Bash"]}}')
        self.register("claude-code")
        self.assertNotIn("hooks", json.loads(path.read_text()))
        for _ in range(2):
            self.register("claude-code", True)
        data = json.loads(path.read_text())
        self.assertEqual(data["permissions"]["deny"], ["Bash"])
        allowed = data["permissions"]["allow"]
        self.assertIn("Read", allowed)
        self.assertEqual(allowed.count("mcp__lucid-workflow__knowledge_upsert"), 1)
        self.assertIn("mcp__lucid-workflow__workflow_bootstrap_readonly", allowed)
        self.assertEqual(len(data["hooks"]["Stop"]), 1)
        self.assertEqual(len(data["hooks"]["UserPromptSubmit"]), 1)
        self.assertEqual(data["hooks"]["PreToolUse"][0]["matcher"], "^(Edit|Write|MultiEdit)$")
        self.assertTrue(any("bootstrap_readonly" in item.get("matcher", "")
                            for item in data["hooks"]["PostToolUse"]))

    def test_refuses_to_grant_to_another_command(self):
        path = self.home / ".claude.json"
        original = '{"mcpServers":{"lucid-workflow":{"command":"other"}}}'
        path.write_text(original)
        with self.assertRaises(ValueError):
            self.register("claude-code", True)
        self.assertEqual(path.read_text(), original)
        self.assertFalse((self.home / ".claude/settings.json").exists())

    def test_bridge_reloads_port_and_never_follows_redirects(self):
        with patch.object(stdio_bridge, "load_endpoint") as load, patch.object(stdio_bridge, "HTTPConnection") as http:
            response = http.return_value.getresponse.return_value
            response.status = 202
            for port in (1357, 2468):
                load.return_value = {"url": f"http://127.0.0.1:{port}/mcp"}
                self.assertIsNone(stdio_bridge.forward(self.home, b"{}", {}))
                http.assert_called_with("127.0.0.1", port, timeout=60)
            response.status = 307
            with self.assertRaises(ValueError):
                stdio_bridge.forward(self.home, b"{}", {})
            load.return_value = {"url": "http://example.org:80/mcp"}
            with self.assertRaises(ValueError):
                stdio_bridge.forward(self.home, b"{}", {})
            self.assertEqual(http.call_count, 3)
