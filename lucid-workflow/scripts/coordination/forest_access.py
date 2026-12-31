"""Coordinate forest access for one service instance without a dependency on MCP."""

from __future__ import annotations

import hashlib
from contextlib import contextmanager
from pathlib import Path
from threading import Lock
from typing import Any

import forest_knowledge
from forest_context import find_context
from knowledge_review import KnowledgeReview, load_baseline
from check_doc_forest import ConfigError, ForestChecker, MissingForestConfig, check_forest

__all__ = ["ConfigError", "ForestAccess", "MissingForestConfig"]


class ForestAccess:
    def __init__(self, state_directory: Path):
        self._directory = state_directory / "knowledge"
        self._observed: set[str] = set()
        self._lock = Lock()

    def lock_path(self, root: Path) -> Path:
        return self._directory / hashlib.sha256(str(root).encode()).hexdigest()

    @staticmethod
    def review_root(root: Path) -> Path | None:
        """An unbound alias or missing config disables review. Offline roots do not."""
        if not root.is_absolute():
            return None
        root = root.resolve()
        return None if ForestChecker.config_missing(root) else root

    def _observe(self, root: Path) -> bool:
        # Read-only operations remember a mirror only for this service instance.
        if not (root / ".doc-forest").is_dir():
            return False
        with self._lock:
            self._observed.add(self.lock_path(root).name)
        return True

    def check_mirror(self, root: Path, *, remember: bool = False, initialize: bool = False) -> None:
        """Allow first use, but never replace a previously observed mirror during an outage."""
        mirror = root / ".doc-forest"
        marker = self.lock_path(root).with_suffix(".mirror")
        if not self._observe(root):
            with self._lock:
                if marker.stem in self._observed:
                    raise OSError(f"森林镜像目录不可用: {mirror}")
            try:
                marker.stat()
            except FileNotFoundError:
                if mirror.is_symlink() or mirror.exists():
                    raise OSError(f"森林镜像目录不可用: {mirror}")
                if not initialize:
                    return
                mirror.mkdir(exist_ok=True)
            else:
                raise OSError(f"森林镜像目录不可用: {mirror}")
        if remember and not marker.exists():
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.touch()

    def validate(self, root: Path, paths: list[str] | None = None) -> dict[str, Any]:
        report = check_forest(root, paths)
        self._observe(root)
        return report

    def knowledge_root(self, root: Path, *, remember: bool = False) -> Path:
        root = ForestChecker(root).root
        self.check_mirror(root, remember=remember)
        return root

    def review_catalog(self, root: Path) -> forest_knowledge.Index:
        return forest_knowledge.index(self.knowledge_root(root, remember=True))

    def claim_baseline(self, root: Path) -> str:
        return forest_knowledge.review_baseline(self.knowledge_root(root, remember=True))

    @staticmethod
    def deferred_snapshot(root: Path, paths: dict) -> dict[str, Any]:
        # Probe an entry, since stat(root) may succeed without search permission.
        # An offline project must not appear to have deleted every tracked file.
        try:
            (root / ".doc-forest.yml").lstat()
            stamps, partial = forest_knowledge.source_stamps(root, paths)
            return {"stamps": stamps, "partial": partial}
        except OSError:
            return {"partial": bool(paths)}

    def open_review(self, root: Path) -> KnowledgeReview:
        return KnowledgeReview(root, self.review_catalog(root))

    def defer_review(self, root, title, baseline, changed_paths, criteria, verification):
        before = load_baseline(baseline)
        payload = {"deferred": baseline, "title": title, "criteria": criteria,
                   "verification": verification, "changed_paths": changed_paths}
        if changed_paths is None and not before.get("unknown") and "incomplete" in before:
            payload.update(self.deferred_snapshot(root, before["paths"]))
        return payload

    @staticmethod
    def validate_changed_paths(paths):
        forest_knowledge.validate_changed_paths(paths)

    @staticmethod
    def valid_entry_id(entry_id: str) -> bool:
        return forest_knowledge.ID.fullmatch(entry_id) is not None

    @staticmethod
    def new_history() -> forest_knowledge.DeliveryHistory:
        return forest_knowledge.DeliveryHistory()

    def locate(self, root, task, *, use_cache, knowledge_limit, **options):
        report = find_context(root, task, use_cache=use_cache, knowledge_limit=knowledge_limit, **options)
        try:
            self.check_mirror(root, remember=use_cache)
        except OSError as exc:
            if knowledge_limit:
                report["knowledge_error"] = str(exc)
        return report

    @staticmethod
    def read_knowledge(root, entry_id, task, limit, offset, kind, history):
        if bool(entry_id) == bool(task.strip()):
            raise ValueError("请指定 entry_id 或 task 中的一项。查全文只传 project_root 和 entry_id，省略 task、kind。搜索只传 project_root 和 task，省略 entry_id。")
        if entry_id and kind:
            raise ValueError("kind 仅用于按任务检索。查全文只传 project_root 和 entry_id，省略 task、kind。")
        if entry_id:
            row = forest_knowledge.read(root, entry_id)
            if history is not None:
                history.remember(row)
            return row
        return forest_knowledge.search(root, task, [], [], [], limit, offset, kind, history)

    def write_knowledge(self, root, guard, kind, title, content, **options):
        @contextmanager
        def guarded_write():
            with guard:
                # Recheck after waiting for the knowledge lock and validating the lease.
                self.check_mirror(root, remember=True, initialize=True)
                yield

        return forest_knowledge.upsert(
            root, self.lock_path(root), kind, title, content, write_guard=guarded_write(), **options,
        )
