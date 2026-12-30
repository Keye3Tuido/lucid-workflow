"""Forest checks and mirror availability without an MCP server or task database."""

import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "lucid-workflow" / "scripts"
sys.path.insert(0, str(SCRIPTS))

from check_doc_forest import check_forest
from coordination.forest_access import ConfigError, ForestAccess, MissingForestConfig


class ForestAccessTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        base = Path(temporary.name).resolve()
        self.root = base / "project"
        self.root.mkdir()
        self.config = self.root / ".doc-forest.yml"
        self.config.write_bytes((SCRIPTS.parent / "assets/doc-forest.yml").read_bytes())
        self.mirror = self.root / ".doc-forest"
        self.state = base / "state"
        self.access = ForestAccess(self.state)

    def test_missing_invalid_and_offline_are_distinct(self):
        self.config.write_text("invalid")
        self.assertEqual(self.access.review_root(self.root), self.root)
        with self.assertRaises(ConfigError):
            self.access.review_catalog(self.root)
        self.config.unlink()
        self.assertIsNone(self.access.review_root(self.root))
        with self.assertRaises(MissingForestConfig):
            self.access.validate(self.root)
        self.root.rmdir()
        self.assertEqual(self.access.review_root(self.root), self.root)
        self.assertEqual(self.access.deferred_snapshot(self.root, {"order.py": None}), {"partial": True})

    def test_validation_matches_cli_and_only_observes_mirror_in_memory(self):
        self.mirror.mkdir()
        for paths in (None, ["."]):
            self.assertEqual(self.access.validate(self.root, paths), check_forest(self.root, paths))
        self.assertFalse(self.state.exists())
        self.mirror.rmdir()
        with self.assertRaises(OSError):
            self.access.check_mirror(self.root, remember=True, initialize=True)
        self.assertFalse(self.mirror.exists())

    def test_first_write_and_restart_do_not_confuse_a_lost_mirror_with_first_use(self):
        self.access.knowledge_root(self.root, remember=True)
        self.assertFalse(self.mirror.exists())
        self.access.check_mirror(self.root, remember=True, initialize=True)
        self.mirror.rmdir()
        restarted = ForestAccess(self.state)
        with self.assertRaises(OSError):
            restarted.claim_baseline(self.root)
        with self.assertRaises(OSError):
            restarted.review_catalog(self.root)
        self.assertFalse(self.mirror.exists())
