#!/usr/bin/env python3
"""Rolling JSONL operation audit for shared state files."""

from __future__ import annotations

import hashlib
import json
import os
import uuid
from pathlib import Path
from typing import Any, Callable

from yaml_common import atomic_write_text, file_lock, load_yaml, utc_now


AUDIT_MAX_OPERATIONS = 100
AUDIT_RETAINED_OPERATIONS = 50


def audit_path(state_path: Path, kind: str) -> Path:
    if kind == "requirements":
        return state_path.with_name("requirements-audit.jsonl")
    return state_path.with_name(".agent-workflow-audit.jsonl")


def append_event(path: Path, event: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as target:
        target.write(json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n")
        target.flush()
        os.fsync(target.fileno())


def compact_audit(path: Path) -> None:
    """Keep the newest complete operations without splitting their events."""
    if not path.is_file():
        return
    records = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            return
        if not isinstance(event, dict) or not isinstance(event.get("operation_id"), str):
            return
        records.append((event["operation_id"], line))
    operation_ids = list(dict.fromkeys(operation_id for operation_id, _ in records))
    if len(operation_ids) <= AUDIT_MAX_OPERATIONS:
        return
    retained_ids = set(operation_ids[-AUDIT_RETAINED_OPERATIONS:])
    retained = [f"{line}\n" for operation_id, line in records if operation_id in retained_ids]
    atomic_write_text(path, "".join(retained))


def metadata(path: Path, kind: str, arguments: Any) -> dict[str, Any]:
    actor = None
    session_id = None
    if kind == "requirements":
        actor = getattr(arguments, "session_id", None)
        session_id = actor
    else:
        actor = getattr(arguments, "executor", None) or os.environ.get("AGENT_WORKFLOW_SESSION_ID")
        session_id = os.environ.get("AGENT_WORKFLOW_SESSION_ID") or actor
    result = {
        "operation_id": uuid.uuid4().hex,
        "time": utc_now(),
        "kind": kind,
        "operation": getattr(arguments, "command", "write"),
        "actor": actor or "unknown",
        "session_id": session_id or "unknown",
    }
    target_id = getattr(arguments, "id", None)
    if target_id:
        result["target_id"] = target_id
    to = getattr(arguments, "to", None)
    if to:
        result["to"] = to
    if kind == "todos" and target_id and path.is_file():
        try:
            data = load_yaml(path)
            task = next(
                (item for item in data.get("tasks", []) if item.get("id") == target_id),
                None,
            )
            if task:
                result["from"] = task.get("status")
        except Exception:
            pass
    return result


class ReviewJournal:
    """Coordinate one locked review file with the task database's commit receipt."""

    def __init__(self, path: Path, committed: Callable[[str, str], bool]):
        self.path = path
        self.pending = path.with_name("acceptance.pending.json")
        self.committed = committed
        self.operation: dict[str, Any] = {}

    def stage(self, proposed: str) -> None:
        record = {
            "operation": self.operation,
            "previous": self.path.read_bytes().decode("utf-8"),
            "digest": hashlib.sha256(proposed.encode("utf-8")).hexdigest(),
        }
        atomic_write_text(self.pending, json.dumps(record, ensure_ascii=False))

    def recover(self) -> None:
        """Called under the file lock. Never replay task changes or overwrite a later edit."""
        if not self.pending.exists():
            return
        record = json.loads(self.pending.read_text(encoding="utf-8"))
        operation = record["operation"]
        op_id = operation["operation_id"]
        if (not isinstance(op_id, str) or not op_id
                or hashlib.sha256(operation["session_id"].encode("utf-8")).hexdigest() != self.path.parent.name
                or not isinstance(record["previous"], str) or not isinstance(record["digest"], str)):
            raise ValueError("恢复记录与会话不匹配")
        current = self.path.read_bytes()
        committed = self.committed(self.path.parent.name, op_id)
        if not committed and current != record["previous"].encode("utf-8"):
            if hashlib.sha256(current).hexdigest() != record["digest"]:
                raise ValueError("复核文件已被其他操作更改，无法自动还原")
            atomic_write_text(self.path, record["previous"])
        log = audit_path(self.path, "requirements")
        event = "committed" if committed else "failed"
        raw = log.read_bytes()
        if raw and not raw.endswith(b"\n"):
            # A failed append can end mid-character, or just before the newline.
            prefix, _, tail = raw.rpartition(b"\n")
            try:
                json.loads(tail)
            except (ValueError, UnicodeError):
                raw = prefix + b"\n" if prefix else b""
            else:
                raw += b"\n"
            atomic_write_text(log, raw.decode("utf-8"))
        for line in raw.splitlines():
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(row, dict) and row.get("operation_id") == op_id and row.get("event") == event:
                break
        else:
            entry = {**operation, "event": event, "time": utc_now()}
            if committed:
                entry["state_sha256"] = record["digest"]
            else:
                entry["error"] = "验收事务未提交"
            append_event(log, entry)
        self.pending.unlink()


def perform(
    path: Path,
    kind: str,
    arguments: Any,
    write: Callable[[], Any],
) -> Any:
    """Run a state write and its audit events under the same stable file lock."""
    log_path = audit_path(path, kind)
    with file_lock(path):
        operation = metadata(path, kind, arguments)
        journal = getattr(arguments, "review_journal", None)
        if journal:
            journal.recover()
            journal.operation = operation
        append_event(log_path, {"event": "prepared", **operation})
        try:
            result = write()
        except BaseException as exc:
            if journal and journal.pending.exists():
                journal.recover()
                raise
            if isinstance(exc, OSError):
                error = "文件系统操作失败"
            elif isinstance(exc, ValueError):
                error = "状态或数据校验失败"
            else:
                error = "状态写入失败"
            failure = {
                "event": "failed",
                **operation,
                "error_type": type(exc).__name__,
                "error": error,
            }
            try:
                append_event(log_path, failure)
                compact_audit(log_path)
            except OSError:
                pass
            raise
        try:
            completed = {
                "event": "committed",
                **operation,
                "time": utc_now(),
                "state_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            }
            if isinstance(result, dict) and result.get("id"):
                completed["target_id"] = result["id"]
            append_event(log_path, completed)
            compact_audit(log_path)
            if journal:
                journal.pending.unlink()
        except (OSError, UnicodeError):
            if not journal:
                raise
            result["warning"] = "audit_pending: 任务已验收，审计收尾待恢复。请勿重复验收。"
        return result
