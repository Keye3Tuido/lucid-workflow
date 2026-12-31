"""Optional local Codex and Claude Code delivery reminder. No transcript access or project writes."""

from __future__ import annotations

import hashlib
import json
import sys
import time
from pathlib import Path

REMINDER = (
    "本轮编辑尚未通过 Lucid 交付复核。请复用原任务；遗漏时先用 workflow.bootstrap_readonly "
    "和 tasks.add 补登记。验证后 tasks.complete 传 project、agent、session_id、task_id、verification、changed_paths。"
    "同一规则调整先用 knowledge.read 查原规格，以 entry_id 和最新 revision 更新，保留其他内容。"
    "行为变化须用 knowledge.upsert 保存规则、数值与例外并关联源码，确认 tasks.complete 已成功后再 workflow.checkpoint "
    "传 project、session_id、project_root、requirement_results 和已有的会话 revision。普通交付不传 task_ids 和 user_evidence，不用知识条目的版本代替会话版本。"
    "没有已登记要求且 revision 为空时传 requirement_results=[]，不传 task_ids、user_evidence、revision。"
    "权限被拒或服务不可用时不要绕过限制，请报告缺口。"
)


def start_context(root: Path, session: str) -> str:
    # A host may keep one conversation open across workspaces and turns.
    identity = json.dumps([str(root), session]).encode()
    scope = {"project_root": str(root), "session_id": "lucid-" + hashlib.sha256(identity).hexdigest()[:32]}
    return (
        "仅开发任务：编辑前先调用 Lucid workflow.bootstrap_readonly，参数直接使用 "
        + json.dumps(scope, ensure_ascii=False)
        + "。需要会话标识时完整复用该 session_id，项目用返回的 project。"
        "编辑前先 tasks.add 认领，验收条件与规格沿用用户的语言和关键术语。工具未加载时按名称搜索 workflow_bootstrap_readonly、tasks_add。"
        "knowledge.read 检索只传 project_root、task，读全文只传 project_root、entry_id，均省略 session_id、task_id。"
        "更新时保留 entry_id 并使用返回的 revision。不要因命令被拒而重复尝试，报告验证缺口。"
    )


def handle(event: dict, state: Path) -> dict:
    keys = [event.get("cwd"), event.get("session_id"), event.get("turn_id", "session")]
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
    preflight = pending.with_suffix(".preflight")
    waiting = pending.with_suffix(".waiting")
    kind = event.get("hook_event_name")
    if kind == "UserPromptSubmit":
        preflight.unlink(missing_ok=True)
        waiting.unlink(missing_ok=True)
        return {"hookSpecificOutput": {"hookEventName": kind, "additionalContext": start_context(root, session)}}
    if kind in {"Stop", "Interrupt", "SessionEnd"}:
        try:
            pending.unlink()
        except FileNotFoundError:
            pass
        else:
            if kind == "Stop" and not event.get("stop_hook_active"):
                return {"decision": "block", "reason": REMINDER}
        preflight.unlink(missing_ok=True)
        waiting.unlink(missing_ok=True)
        return {}
    name = event.get("tool_name", "")
    normalized = name.replace("-", "_").replace(".", "_")
    if kind == "PreToolUse" and name in {"Edit", "Write", "MultiEdit"}:
        # Retrying an edit is not a bootstrap. Bound the delay if MCP is offline.
        if preflight.exists():
            return {}
        state.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            waiting.touch(mode=0o600, exist_ok=False)
        except FileExistsError:
            if not 0 <= time.time() - waiting.stat().st_mtime < 60:
                return {}
        return {"hookSpecificOutput": {
            "hookEventName": kind, "permissionDecision": "deny",
            "permissionDecisionReason": "请立即调用 mcp__lucid-workflow__workflow_bootstrap_readonly，"
            "不能只搜索工具或重试编辑。" + start_context(root, session)
            + "服务不可用时报告缺口，首次暂缓 60 秒后恢复宿主原审批。",
        }}
    if kind != "PostToolUse":
        return {}
    if normalized == "mcp__lucid_workflow__workflow_bootstrap_readonly":
        args = event.get("tool_input")
        if isinstance(args, dict) and args.get("project_root") == str(root):
            state.mkdir(parents=True, exist_ok=True, mode=0o700)
            preflight.touch(mode=0o600)
        return {}
    if name in {"apply_patch", "Edit", "Write", "MultiEdit"}:
        state.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            pending.touch(mode=0o600, exist_ok=False)
        except FileExistsError:
            return {}
        return {"hookSpecificOutput": {"hookEventName": kind, "additionalContext": REMINDER}}
    if normalized != "mcp__lucid_workflow__workflow_checkpoint":
        return {}
    args = event.get("tool_input")
    response = event.get("tool_response")
    if not isinstance(args, dict):
        return {}
    if args.get("project_root") != str(root) or not isinstance(args.get("requirement_results"), list):
        return {}
    if isinstance(response, dict):
        if response.get("isError") or response.get("is_error"):
            return {}
        response = response.get("structuredContent") or response.get("structured_content") or response
    if isinstance(response, list) and len(response) == 1 and isinstance(response[0], dict):
        response = response[0].get("text")
    try:
        data = json.loads(response) if isinstance(response, str) else response
    except ValueError:
        return {}
    if (isinstance(data, dict) and data.get("requirements_passed") is True
            and not data.get("isError") and not data.get("is_error")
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
