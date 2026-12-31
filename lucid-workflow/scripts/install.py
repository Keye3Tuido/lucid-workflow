#!/usr/bin/env python3
"""Install the shared Skill, host links, and merged guidance in one command."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import uuid
from pathlib import Path

from host_setup import host_folder, register
from install_links import create_link, install_shared, preflight_hosts, validate_skill
from yaml_common import atomic_write_text

HOSTS = {
    "codex": (".codex/skills", ".codex/AGENTS.md"),
    "claude-code": (".claude/skills", ".claude/CLAUDE.md"),
    "kiro": (".kiro/skills", ".kiro/steering/AGENTS.md"),
    "deepseek": (".deepseek/skills", ".deepseek/instructions.md"),
}
START = "<!-- lucid-workflow:start -->"
END = "<!-- lucid-workflow:end -->"
LEGACY = ("<!-- agent-workflow:start -->", "<!-- agent-workflow:end -->")


def guidance_span(text: str, target: Path) -> tuple[int, int] | None:
    markers = []
    fence = ""
    offset = 1 if text.startswith("\ufeff") else 0
    for line in text[offset:].splitlines(keepends=True):
        body = line.rstrip("\r\n")
        match = re.fullmatch(r" {0,3}(`{3,}|~{3,})(.*)", body)
        if fence:
            if match and match[1].startswith(fence) and not match[2].strip():
                fence = ""
        elif match and (match[1][0] == "~" or "`" not in match[2]):
            fence = match[1]
        elif not body.startswith(("    ", "\t")):
            token = body.strip(" \t")
            if token in (START, END, *LEGACY):
                start = offset + body.index(token)
                markers.append((token, start, start + len(token)))
            elif token.startswith((START, END, *LEGACY)):
                raise ValueError(f"指导标记应独占一行: {target}")
        offset += len(line)
    if not markers:
        if fence:
            raise ValueError(f"代码块未闭合，无法追加指导: {target}")
        return None
    if tuple(row[0] for row in markers) not in ((START, END), LEGACY):
        raise ValueError(f"现有指导标记不完整或重复: {target}")
    return markers[0][1], markers[1][2]


def merge_guidance(template: Path, target: Path) -> str:
    existed = target.exists()
    incoming = template.read_text(encoding="utf-8").strip()
    if (not incoming.startswith(START) or not incoming.endswith(END)
            or incoming.count(START) != 1 or incoming.count(END) != 1
            or any(marker in incoming for marker in LEGACY)):
        raise ValueError("指导模板必须包含一对 lucid-workflow 标记")
    if not target.exists():
        result = incoming + "\n"
    else:
        current = target.read_bytes().decode("utf-8")
        span = guidance_span(current, target)
        if span:
            start, end = span
            result = current[:start] + incoming + current[end:]
        else:
            result = current + "\n\n" + incoming + "\n"
    if existed and current == result:
        return "guidance-unchanged"
    if target.exists():
        backup = target.with_name(f"{target.name}.backup-lucid-{uuid.uuid4().hex}")
        backup.write_bytes(target.read_bytes())
    atomic_write_text(target, result)
    return "guidance-merged" if existed else "guidance-created"


def host_paths(name: str) -> tuple[Path, Path]:
    skills, guidance = HOSTS[name]
    if name in ("codex", "claude-code"):
        folder = host_folder(name)
        return folder / "skills", folder / Path(guidance).name
    return Path.home() / skills, Path.home() / guidance


def selected_hosts(values: list[str]) -> list[str]:
    if "all" in values:
        return list(HOSTS)
    if "auto" in values:
        return [name for name in HOSTS if host_paths(name)[0].parent.is_dir()]
    return [value for value in values if value in HOSTS]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=Path(__file__).resolve().parent.parent)
    parser.add_argument("--shared-root", type=Path, default=Path.home() / ".agents")
    parser.add_argument(
        "--host",
        action="append",
        default=[],
        choices=("auto", "all", *HOSTS.keys(), "kimi", "kimi-code"),
        help="默认 auto；可重复，all 安装全部支持的宿主",
    )
    parser.add_argument("--mcp-state", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--enable-development", action="store_true", help="授权 Lucid 开发工具和交付提醒")
    parser.add_argument("--use-existing", action="store_true", help="确认复用已有共享实体")
    return parser


def main() -> int:
    arguments = build_parser().parse_args()
    if arguments.enable_development and not arguments.mcp_state:
        raise SystemExit("请通过 install_mcp.py --enable-development 配置宿主")
    actions = []
    try:
        source = arguments.source.expanduser().resolve()
        shared_root = arguments.shared_root.expanduser().resolve()
        target = shared_root / "skills" / "lucid-workflow"
        requested = arguments.host or ["auto"]
        hosts = selected_hosts(requested)
        shared_only = [name for name in ("kimi", "kimi-code") if "all" in requested or name in requested]
        host_dirs = [host_paths(name)[0] for name in hosts]
        validate_skill(source)
        preflight_hosts(host_dirs, target)
        actions.append({"action": install_shared(source, target, arguments.use_existing), "path": str(target)})
        for name in shared_only:
            actions.append({"action": "shared-only", "host": name, "path": str(target)})
        template = source / "assets" / "AGENTS.template.md"
        for name in hosts:
            skills_dir, guidance = host_paths(name)
            actions.append({"action": create_link(skills_dir, target), "path": str(skills_dir / "lucid-workflow")})
            actions.append({"action": merge_guidance(template, guidance), "path": str(guidance)})
        actions.append({"action": merge_guidance(template, shared_root / "AGENTS.md"), "path": str(shared_root / "AGENTS.md")})
        if arguments.mcp_state:
            for name in dict.fromkeys(hosts):
                if name in ("codex", "claude-code"):
                    try:
                        actions.append(register(name, target, arguments.mcp_state, arguments.enable_development))
                    except (ValueError, AttributeError, TypeError) as exc:
                        if arguments.enable_development:
                            raise
                        # Keep custom connectors usable across service upgrades.
                        actions.append({"host": name, "registered": False, "notice": str(exc)})
    except (ValueError, OSError, AttributeError, TypeError) as exc:
        print(json.dumps({"ok": False, "actions": actions, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1
    print(json.dumps({"ok": True, "actions": actions, "hosts": hosts, "shared_only_hosts": shared_only}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
