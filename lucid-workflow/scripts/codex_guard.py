"""Optional local Codex delivery reminder. No transcript access or project writes."""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

REMINDER = (
    "本轮编辑尚未通过 Lucid 交付复核。请复用原任务；遗漏时先用 workflow.bootstrap_readonly "
    "和 tasks.add 补登记。验证后 tasks.complete 传 changed_paths。"
    "行为变化须用 knowledge.upsert 保存规则、数值与例外并关联源码，再 workflow.checkpoint "
    "传 project_root、requirement_results 和已有的 revision。仅查询状态不算交付。"
    "没有已登记要求且 revision 为空时传 requirement_results=[]，不传 task_ids、user_evidence、revision。"
    "权限被拒或服务不可用时不要绕过限制，请报告缺口。"
)


def handle(event: dict, state: Path) -> dict:
    keys = [event.get(key) for key in ("cwd", "session_id", "turn_id")]
    if not all(isinstance(key, str) and key for key in keys):
        return {}
    cwd, session, turn = keys
    if not Path(cwd).is_absolute():
        return {}
    cwd = Path(cwd).resolve()
    root = next((p for p in (cwd, *cwd.parents) if (p / ".doc-forest.yml").is_file()), None)
    if root is None:
        return {}
    token = json.dumps([str(root), session, turn, event.get("agent_id")]).encode()
    pending = state / hashlib.sha256(token).hexdigest()
    kind = event.get("hook_event_name")
    if kind in {"Stop", "Interrupt"}:
        try:
            pending.unlink()
        except FileNotFoundError:
            return {}
        if kind == "Stop" and not event.get("stop_hook_active"):
            return {"decision": "block", "reason": REMINDER}
        return {}
    if kind != "PostToolUse":
        return {}
    name = event.get("tool_name", "")
    if name in {"apply_patch", "Edit", "Write"}:
        state.mkdir(parents=True, exist_ok=True, mode=0o700)
        pending.touch(mode=0o600, exist_ok=True)
        return {"hookSpecificOutput": {"hookEventName": kind, "additionalContext": REMINDER}}
    if name.replace("-", "_").replace(".", "_") != "mcp__lucid_workflow__workflow_checkpoint":
        return {}
    args = event.get("tool_input")
    response = event.get("tool_response")
    if not isinstance(args, dict) or not isinstance(response, dict):
        return {}
    if args.get("project_root") != str(root) or not isinstance(args.get("requirement_results"), list):
        return {}
    data = response.get("structuredContent") or response.get("structured_content")
    if (isinstance(data, dict) and data.get("requirements_passed") is True
            and not response.get("isError") and not response.get("is_error")
            and not data.get("knowledge_review") and not data.get("warning")):
        pending.unlink(missing_ok=True)
    return {}


if __name__ == "__main__":
    try:
        result = handle(json.load(sys.stdin), Path.home() / ".local/state/agent-workflow/codex-turns")
    except (OSError, ValueError, TypeError, AttributeError) as error:
        print(f"Lucid delivery reminder unavailable: {type(error).__name__}", file=sys.stderr)
        result = {}
    print(json.dumps(result))
