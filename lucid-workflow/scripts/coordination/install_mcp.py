"""Install Lucid Workflow with its recommended single-instance MCP service."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import venv
from pathlib import Path
from typing import Any

if __package__:
    from .service_control import default_state_directory
else:
    # Isolated Python omits the script directory from the import path.
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    try:
        from service_control import default_state_directory
    finally:
        sys.path.pop(0)

SKILL_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = SKILL_ROOT / "scripts"


def run_json(arguments: list[str], environment: dict[str, str]) -> dict[str, Any]:
    completed = subprocess.run(
        arguments,
        capture_output=True,
        text=True,
        env=environment,
        check=False,
    )
    if completed.returncode != 0:
        raise RuntimeError(completed.stderr.strip() or completed.stdout.strip())
    try:
        return json.loads(completed.stdout.strip().splitlines()[-1])
    except (IndexError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"服务管理命令没有返回有效 JSON: {completed.stdout!r}") from exc


def service_python(venv_directory: Path) -> Path:
    return venv_directory / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def ensure_dependencies(state_directory: Path, requirements: Path) -> None:
    python = service_python(state_directory / "venv")
    digest = hashlib.sha256(requirements.read_bytes()).hexdigest()
    marker = state_directory / "requirements.sha256"
    if not marker.is_file() or marker.read_text(encoding="utf-8").strip() != digest:
        # An interrupted pip run must not leave a stale "already installed" marker.
        marker.unlink(missing_ok=True)
        subprocess.run(
            [
                str(python),
                "-m",
                "pip",
                "install",
                "--disable-pip-version-check",
                "-q",
                "-r",
                str(requirements),
            ],
            env=os.environ.copy(),
            check=True,
        )
        marker.write_text(digest + "\n", encoding="utf-8")


def install(state_directory: Path, host: str = "auto", *, development: bool = False) -> dict[str, Any]:
    state_directory = state_directory.resolve()
    state_directory.mkdir(parents=True, exist_ok=True)
    environment = os.environ.copy()
    venv_directory = state_directory / "venv"
    python = service_python(venv_directory)
    if not python.is_file():
        venv.EnvBuilder(with_pip=True).create(venv_directory)
    ensure_dependencies(state_directory, SCRIPTS / "coordination" / "requirements.txt")

    completed = subprocess.run(
        [str(python), "-B", str(SCRIPTS / "install.py"), "--host", host, "--use-existing",
         "--mcp-state", str(state_directory), *(["--enable-development"] if development else [])],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    if completed.returncode != 0:
        raise RuntimeError(completed.stderr.strip() or completed.stdout.strip())

    control = SCRIPTS / "coordination" / "service_control.py"
    status = run_json([str(python), "-B", str(control), "status", "--state-dir", str(state_directory)], environment)
    current_version = (SKILL_ROOT / "VERSION").read_text(encoding="utf-8").strip()
    if status.get("running"):
        endpoint = status.get("endpoint", {})
        if endpoint.get("service_version") != current_version:
            run_json([str(python), "-B", str(control), "stop", "--state-dir", str(state_directory)], environment)
    started = run_json([str(python), "-B", str(control), "ensure", "--state-dir", str(state_directory)], environment)
    return {
        "connections": [row for row in json.loads(completed.stdout)["actions"] if "registered" in row],
        "service_version": current_version,
        "action": started["action"],
        "endpoint": started["endpoint"],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="auto")
    parser.add_argument("--state-dir", type=Path, default=default_state_directory())
    parser.add_argument("--enable-development", action="store_true", help="授权 Lucid 开发工具和交付提醒")
    arguments = parser.parse_args()
    try:
        result = install(arguments.state_dir, arguments.host, development=arguments.enable_development)
        print(json.dumps({"ok": True, **result}, ensure_ascii=False))
        return 0
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
