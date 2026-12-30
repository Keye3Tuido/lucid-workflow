"""Check for a release after MCP is ready. Only the installed singleton upgrades itself."""

from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
import time
import zipfile
from pathlib import Path
from typing import Callable

import update_skill
from yaml_common import atomic_write_text, file_lock

from .service_control import default_state_directory
from .service_handoff import Candidate

Activate = Callable[[Candidate, Callable[[], bool]], None]


THROTTLE_SECONDS = 600
LOG = logging.getLogger("mcp.startup_update")


class StartupUpdate:
    def __init__(self, state: Path, root: Path):
        self.state = state / "update-state.json"
        self.root = root
        self.notice: str | None = None
        self._install_lock = threading.Lock()
        self._closing = False

    def start(self, activate: Activate) -> None:
        try:
            shared = Path.home() / ".agents/skills/lucid-workflow"
            if (os.environ.get("LUCID_WORKFLOW_NO_UPDATE") == "1" or shared.is_symlink()
                    or self.root != shared.resolve() or self.state.parent != default_state_directory().resolve()):
                return
            threading.Thread(target=self.run, args=(activate,), name="lucid-workflow-update", daemon=True).start()
        except Exception:
            self._failed()

    def close(self) -> None:
        # Wait only for a local installation already in progress, never for network I/O.
        with self._install_lock:
            self._closing = True

    def _failed(self) -> None:
        self.notice = "Lucid Workflow 后台更新未完成，请查看 service.log。"
        LOG.exception(self.notice)

    def _previous(self) -> dict:
        try:
            data = json.loads(self.state.read_text(encoding="utf-8"))
            if (isinstance(data, dict) and data.get("status") in ("current", "updated", "error")
                    and 0 <= time.time() - float(data["checked_at"]) < THROTTLE_SECONDS):
                return data
        except (FileNotFoundError, ValueError, TypeError, KeyError, OverflowError):
            pass
        return {}

    def _save(self, status: str, latest: str | None = None) -> None:
        data = {"checked_at": time.time(), "status": status, "latest": latest}
        atomic_write_text(self.state, json.dumps(data) + "\n")

    def run(self, activate: Activate) -> None:
        try:
            with file_lock(self.state):
                try:
                    self._check(activate)
                except Exception:
                    self._failed()
                    self._save("error")
        except Exception:
            self._failed()

    def _check(self, activate: Activate) -> None:
        if self._previous():
            return
        self._save("checking")
        with tempfile.TemporaryDirectory(prefix="lucid-workflow-download-") as directory:
            info, package = update_skill.prepare_update(self.root, "apply", Path(directory))
            if package is None:
                self._save("current", info["current"])
                return
            self._install(package, info, activate)

    def _install(self, package: Path, info: dict, activate: Activate) -> None:
        candidate = Candidate(self.state.parent)
        current = self.root / "scripts/coordination/requirements.txt"
        sync_dependencies = False
        try:
            with zipfile.ZipFile(package) as archive:
                archive.extractall(candidate.directory)
            requirements = candidate.directory / "lucid-workflow/scripts/coordination/requirements.txt"
            sync_dependencies = requirements.read_bytes() != current.read_bytes()
            if sync_dependencies:
                from .install_mcp import ensure_dependencies
                ensure_dependencies(self.state.parent, requirements)
            latest = info["latest"].removeprefix("v")
            candidate.start(latest)

            def install() -> bool:
                with self._install_lock:
                    if self._closing or update_skill.installed_version(self.root) != info["current"]:
                        return False
                    update_skill.apply_package(package, self.root, info["latest"])
                    return True

            activate(candidate, install)
            self._save("updated" if candidate.active else "skipped", latest)
        finally:
            if not candidate.active:
                candidate.close()
                if sync_dependencies:
                    ensure_dependencies(self.state.parent, current)
