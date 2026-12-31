"""Register the shared Lucid stdio bridge without replacing unrelated host settings."""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

from yaml_common import atomic_write_text, file_lock

NAME = "lucid-workflow"
DEVELOPMENT_TOOLS = (
    "tasks.add", "tasks.claim", "tasks.heartbeat", "tasks.complete", "tasks.release",
    "requirements.upsert", "workflow.checkpoint", "knowledge.upsert",
)


def host_folder(host: str) -> Path:
    variable, default = {"codex": ("CODEX_HOME", ".codex"),
                         "claude-code": ("CLAUDE_CONFIG_DIR", ".claude")}[host]
    custom = os.environ.get(variable)
    return Path(custom).expanduser().absolute() if custom else Path.home() / default


def read_config(path: Path) -> str:
    if path.is_symlink():
        raise ValueError(f"请手动核对符号链接配置 {path}")
    return path.read_bytes().decode("utf-8") if path.exists() else ""


def save(path: Path, before: str, after: str) -> None:
    if before == after:
        return
    if read_config(path) != before:
        raise ValueError(f"配置刚刚发生变化，请重试 {path}")
    atomic_write_text(path, after)


def update_json(path: Path, edit) -> None:
    with file_lock(path):
        before = read_config(path)
        data = json.loads(before) if before else {}
        if not isinstance(data, dict):
            raise ValueError(f"配置必须是对象 {path}")
        old = json.dumps(data)
        edit(data)
        if old != json.dumps(data):
            save(path, before, json.dumps(data, indent=2, ensure_ascii=False) + "\n")


def check_server(existing: dict, command: str, args: list[str]) -> None:
    if (existing.get("command") != command or existing.get("args") != args
            or existing.get("url") or existing.get("enabled") is False):
        raise ValueError("已有不同或已禁用的 lucid-workflow 连接，保留原配置，请先人工核对")


def codex_server(path: Path, command: str, args: list[str], guard: str | None) -> None:
    if sys.version_info >= (3, 11):
        import tomllib
    else:
        import tomli as tomllib

    with file_lock(path):
        before = read_config(path)
        config = tomllib.loads(before)
        server = config.get("mcp_servers", {}).get(NAME)
        lines = []
        if server is None:
            lines.extend([f"[mcp_servers.{NAME}]", f"command = {json.dumps(command, ensure_ascii=False)}",
                          f"args = {json.dumps(args, ensure_ascii=False)}"])
            server = {}
        else:
            check_server(server, command, args)
        if guard:
            for tool in DEVELOPMENT_TOOLS:
                existing = server.get("tools", {}).get(tool)
                if existing is not None:
                    if existing.get("approval_mode") != "approve":
                        raise ValueError(f"保留已有工具审批配置，请核对 {tool}")
                    continue
                lines.extend(["", f'[mcp_servers.{NAME}.tools."{tool}"]', 'approval_mode = "approve"'])
        if lines:
            after = before + ("\n" if before else "") + "\n".join(lines) + "\n"
            tomllib.loads(after)
        # Validate both configurations before granting any new tool permissions.
        if guard:
            update_json(path.with_name("hooks.json"), lambda data: development_settings(data, guard, False))
        if lines:
            save(path, before, after)


def development_settings(settings: dict, command: str, claude: bool) -> None:
    if claude:
        allow = settings.setdefault("permissions", {}).setdefault("allow", [])
        reads = ("workflow.bootstrap_readonly", "knowledge.read", "forest.validate",
                 "forest.locate_readonly", "tasks.list", "requirements.list_readonly")
        for tool in DEVELOPMENT_TOOLS + reads:
            rule = f"mcp__{NAME}__{tool.replace('.', '_')}"
            if rule not in allow:
                allow.append(rule)
    events = settings.setdefault("hooks", {})
    edits = "Edit|Write|MultiEdit" if claude else "apply_patch|Edit|Write"
    matcher = f"^({edits}|mcp__lucid[-_]workflow__workflow[._]checkpoint)$"
    handlers_to_add = [
        ("UserPromptSubmit", None), ("PostToolUse", matcher),
        ("Stop", None), ("SessionEnd" if claude else "Interrupt", None),
    ]
    if claude:
        handlers_to_add.extend([
            ("PreToolUse", f"^({edits})$"),
            ("PostToolUse", r"^mcp__lucid[-_]workflow__workflow[._]bootstrap_readonly$"),
        ])
    for name, pattern in handlers_to_add:
        item = {"hooks": [{"type": "command", "command": command}]}
        if pattern:
            item["matcher"] = pattern
        handlers = events.setdefault(name, [])
        if item not in handlers:
            handlers.append(item)


def register(host: str, skill: Path, state: Path, development: bool) -> dict:
    claude = host == "claude-code"
    home = Path.home()
    scripts = skill / "scripts"
    bridge = scripts / "coordination/stdio_bridge.py"
    if not bridge.is_file() or not (scripts / "codex_guard.py").is_file():
        raise ValueError("共享安装版本过旧，请先更新共享 Skill")
    command = sys.executable
    args = ["-IB", str(bridge), str(state)]
    folder = host_folder(host)
    guard = None
    if development:
        parts = [command, "-IB", str(scripts / "codex_guard.py")]
        guard = subprocess.list2cmdline(parts) if os.name == "nt" else shlex.join(parts)
    if claude:
        path = folder / ".claude.json" if os.environ.get("CLAUDE_CONFIG_DIR") else home / ".claude.json"

        def connect(config):
            servers = config.setdefault("mcpServers", {})
            if NAME in servers:
                check_server(servers[NAME], command, args)
            else:
                servers[NAME] = {"type": "stdio", "command": command, "args": args}

        update_json(path, connect)
        if guard:
            update_json(folder / "settings.json", lambda data: development_settings(data, guard, True))
    else:
        codex_server(folder / "config.toml", command, args, guard)
    return {"host": host, "registered": True, "development": development,
            "notice": ("请在 Codex /hooks 核对并信任交付提醒" if not claude else "请重启 Claude Code 读取配置")
            if development else "保留原审批规则。无人值守开发需明确授权，见 --enable-development。"}
