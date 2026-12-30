"""Check for a release after MCP is ready. Only the installed singleton upgrades itself."""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from pathlib import Path
from typing import Callable

import update_skill
from yaml_common import atomic_write_text, file_lock

from .service_control import default_state_directory, verified_endpoint


THROTTLE_SECONDS = 600
LOG = logging.getLogger("mcp.startup_update")


class StartupUpdate:
    def __init__(self, state: Path, root: Path):
        self.state = state / "update-state.json"
        self.root = root
        self.notice: str | None = None
        self._install_lock = threading.Lock()
        self._closing = False

    def start(self, restart: Callable[[], None]) -> None:
        try:
            shared = Path.home() / ".agents/skills/lucid-workflow"
            if (os.environ.get("LUCID_WORKFLOW_NO_UPDATE") == "1" or shared.is_symlink()
                    or self.root != shared.resolve() or self.state.parent != default_state_directory().resolve()):
                return
            threading.Thread(target=self.run, args=(restart,), name="lucid-workflow-update", daemon=True).start()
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
            if (isinstance(data, dict) and data.get("status") in ("current", "updated", "error", "restarting")
                    and 0 <= time.time() - float(data["checked_at"]) < THROTTLE_SECONDS):
                return data
        except (FileNotFoundError, ValueError, TypeError, KeyError, OverflowError):
            pass
        return {}

    def _save(self, status: str, latest: str | None = None) -> None:
        data = {"checked_at": time.time(), "status": status, "latest": latest}
        atomic_write_text(self.state, json.dumps(data) + "\n")

    def run(self, restart: Callable[[], None]) -> None:
        try:
            with file_lock(self.state):
                try:
                    self._check(restart)
                except Exception:
                    self._failed()
                    self._save("error")
        except Exception:
            self._failed()

    def _check(self, restart: Callable[[], None]) -> None:
        previous = self._previous()
        if previous:
            if previous["status"] == "restarting":
                # Verify the live server, not just the files left by the installer.
                endpoint = verified_endpoint(self.state.parent)
                if (endpoint["pid"] != os.getpid()
                        or endpoint["service_version"].removeprefix("v") != previous["latest"]):
                    raise RuntimeError("重启后的 MCP 实例或版本不匹配")
                self._save("updated", previous["latest"])
            return
        self._save("checking")
        with tempfile.TemporaryDirectory(prefix="lucid-workflow-download-") as directory:
            info, package = update_skill.prepare_update(self.root, "apply", Path(directory))
            if package is None:
                self._save("current", info["current"])
                return
            self._install(package, info, restart)

    def _install(self, package: Path, info: dict, restart: Callable[[], None]) -> None:
        # prepare_update has already validated the archive and its version.
        with tempfile.TemporaryDirectory(prefix="lucid-workflow-test-") as directory:
            with zipfile.ZipFile(package) as archive:
                archive.extractall(directory)
            scripts = Path(directory) / "lucid-workflow" / "scripts"
            requirements = scripts / "coordination" / "requirements.txt"
            current = self.root / "scripts/coordination/requirements.txt"
            sync_dependencies = requirements.read_bytes() != current.read_bytes()
            if sync_dependencies:
                from .install_mcp import ensure_dependencies
            try:
                if sync_dependencies:
                    ensure_dependencies(self.state.parent, requirements)
                self._preflight(scripts)
                with self._install_lock:
                    if self._closing or update_skill.installed_version(self.root) != info["current"]:
                        self._save("skipped")
                        return
                    # Persist the intent first so a state write failure cannot strand an upgrade.
                    self._save("restarting", info["latest"].removeprefix("v"))
                    update_skill.apply_package(package, self.root, info["latest"])
                    sync_dependencies = False
                    restart()
            finally:
                if sync_dependencies:
                    ensure_dependencies(self.state.parent, current)

    @staticmethod
    def _preflight(scripts: Path) -> None:
        subprocess.run(
            [sys.executable, "-B", "-c",
             "from pathlib import Path; from coordination.service_process import main; "
             "from coordination.mcp_server import create_server; "
             "server = create_server(Path('probe.sqlite')); "
             "server.streamable_http_app(json_response=True, stateless_http=True)"],
            cwd=scripts.parent.parent, env={**os.environ, "PYTHONPATH": str(scripts)}, check=True, timeout=30,
        )
