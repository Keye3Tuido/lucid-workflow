"""MCP Streamable HTTP adapter for Lucid Workflow coordination."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time
from argparse import Namespace
from contextlib import ExitStack, contextmanager, nullcontext
from functools import lru_cache
from pathlib import Path
from threading import Lock
from typing import Any, Callable, TypedDict

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import ToolAnnotations

import forest_knowledge
from check_doc_forest import ConfigError, ForestChecker, MissingForestConfig, check_forest
from forest_context import find_context
from state_audit import ReviewJournal
from state_files import (
    RevisionMismatch,
    inheritance_quote,
    initialize_requirements,
    load_valid,
    remove_requirement,
    require_session,
    requirements_revision,
    review_requirements,
    upsert_requirement,
    StateError,
)
from yaml_common import YamlError, dump_yaml, file_lock, load_yaml, parse_yaml

from .core import (
    LEASE_LOST_MESSAGE,
    LEASE_SECONDS,
    PAGE_SIZE,
    UNKNOWN_KNOWLEDGE_BASELINE,
    CoordinationError,
    Coordinator,
    LeaseLost,
    page_limit,
)

CACHE_LIMIT = 64 * 1024 * 1024
CACHE_MAX_IDLE = 30 * 86400
READ_ONLY = ToolAnnotations(read_only_hint=True)
DEFAULT_TASK_EXPIRATION = "所有关联任务均已验收或取消后"
REVISION_REQUIRED = (
    "revision_required: 请用 workflow.bootstrap_readonly 取得当前 revision 并核对证据。"
    "新会话可用 workflow.bootstrap 初始化。"
)


@contextmanager
def lease_errors():
    try:
        yield
    except LeaseLost as exc:
        message = str(exc)
        raise ToolError(message if message.startswith("lease_lost:") else LEASE_LOST_MESSAGE) from exc


@contextmanager
def forest_config_errors():
    try:
        yield
    except MissingForestConfig as exc:
        raise ToolError(
            "forest_not_configured: 项目没有 .doc-forest.yml。未接入文档森林的项目可跳过森林检查，"
            "定位代码时可直接搜索源码。使用文档森林前请先确认项目根目录和配置。"
        ) from exc
    except ConfigError as exc:
        raise ToolError(
            "forest_config_invalid: 无法加载森林配置或检查范围。请核对 .doc-forest.yml 和传入的路径或结果上限。"
        ) from exc


def load_workflow_requirements(path: Path) -> dict[str, Any]:
    try:
        return load_valid(path, "requirements")
    except StateError as exc:
        raise ToolError("session_state_invalid: 当前会话要求记录校验失败，请检查并恢复 requirements.yml。") from exc
    except YamlError as exc:
        raise ToolError(
            "requirements_yaml_invalid: 当前会话的 requirements.yml 无法解析。"
            "请用可信副本或可验证的内容修复文件，再恢复会话。"
        ) from exc


class ReviewWarning(TypedDict, total=False):
    warning: str


class AddOptions(ReviewWarning, total=False):
    claimed: bool


class TaskCreated(AddOptions):
    task_id: str


class ClaimResult(ReviewWarning):
    task_id: str | None
    reason: str | None


class KnowledgeReview(ReviewWarning, total=False):
    knowledge_review: dict[str, Any]


class CompletionResult(KnowledgeReview):
    ok: bool


class OperationResult(ReviewWarning):
    ok: bool


class RemovedResult(TypedDict):
    removed: list[str]


class TasksResult(TypedDict):
    tasks: list[dict[str, Any]]
    next_after: str | None


class QuestionCreated(TypedDict):
    question_id: str


class QuestionsResult(TypedDict):
    questions: list[dict[str, Any]]
    next_after: str | None


class EventsResult(TypedDict):
    events: list[dict[str, Any]]
    next_after: int | None


class StatusResult(TypedDict):
    project: str
    service_version: str
    tasks: list[dict[str, Any]]
    open_questions: int
    next_task_after: str | None


class DocumentResult(TypedDict):
    document: dict[str, Any]
    revision: str
    task_reference_conflicts: list[dict[str, Any]]


class ReadOnlyDocumentResult(TypedDict):
    document: dict[str, Any] | None
    revision: str | None
    task_reference_conflicts: list[dict[str, Any]]


class MutationResult(TypedDict):
    result: dict[str, Any]


class ReportResult(TypedDict):
    report: dict[str, Any]


class UpdateNotice(TypedDict, total=False):
    update_notice: str


class BootstrapView(UpdateNotice):
    project: str
    service_version: str
    tasks: list[dict[str, Any]]
    open_questions: list[dict[str, Any]]
    unapplied_decisions: list[dict[str, Any]]
    next_task_after: str | None
    next_question_after: str | None


class BootstrapResult(BootstrapView):
    requirements: dict[str, Any]
    revision: str
    task_reference_conflicts: list[dict[str, Any]]


class ReadOnlyBootstrapResult(BootstrapView):
    requirements: dict[str, Any] | None
    revision: str | None
    task_reference_conflicts: list[dict[str, Any]]


class CheckpointResult(KnowledgeReview):
    tasks: list[dict[str, Any]]
    open_questions: list[dict[str, Any]]
    cleaned: list[str]
    requirements_passed: bool | None
    next_task_after: str | None
    next_question_after: str | None
    unapplied_decisions: list[dict[str, Any]]


class AliasResult(TypedDict):
    project: str
    relocated_ids: dict[str, dict[str, str]]


def next_page(rows: list[dict], limit: int, key: str = "id") -> Any:
    return rows[limit - 1][key] if len(rows) > limit else None


def prune_cache(directory: Path, now: float) -> None:
    caches = []
    for path in directory.iterdir():
        if re.fullmatch(r"[0-9a-f]{64}\.sqlite", path.name) and path.is_file() and not path.is_symlink():
            stat = path.stat()
            caches.append((stat.st_mtime, stat.st_size, path))
    total = sum(size for _, size, _ in caches)
    for updated, size, path in sorted(caches):
        if total <= CACHE_LIMIT and now - updated <= CACHE_MAX_IDLE:
            break
        path.unlink()
        path.with_name(f".{path.name}.lock").unlink(missing_ok=True)
        total -= size


def create_server(
    database: Path,
    *,
    lease_seconds: float = LEASE_SECONDS,
    clock: Callable[[], float] = time.monotonic,
    update_notice: Callable[[], str | None] | None = None,
) -> MCPServer:
    coordinator = Coordinator(database, lease_seconds=lease_seconds, clock=clock)
    server = MCPServer(
        name="lucid-workflow-coordination-poc",
        title="Lucid Workflow Coordination PoC",
        version=(Path(__file__).resolve().parents[2] / "VERSION").read_text(encoding="utf-8").strip(),
        description="Experimental multi-agent coordination without production integration.",
        log_level="ERROR",
    )
    state_directory = database.parent
    project_binding_lock = state_directory / "project-binding"
    sessions_directory = state_directory / "sessions"

    def session_key(session_id: str) -> str:
        return hashlib.sha256(session_id.encode("utf-8")).hexdigest()

    def requirements_path(session_id: str) -> Path:
        if not session_id.strip():
            raise ToolError("session_invalid: session_id 必须是非空字符串")
        return sessions_directory / session_key(session_id) / "requirements.yml"

    def legacy_session_project(path: Path) -> str:
        try:
            document = load_yaml(path)
        except YamlError:
            # The legacy writer stores the session header before requirements and review results.
            header, marker, _ = path.read_bytes().partition(b"\nnext_requirement_number:")
            if not marker:
                raise
            document = parse_yaml(header.decode("utf-8"), path)
        session = document.get("session") if isinstance(document, dict) else None
        session_id = session.get("id") if isinstance(session, dict) else None
        project = session.get("project_root") if isinstance(session, dict) else None
        if (not isinstance(session_id, str) or not session_id.strip()
                or session_key(session_id) != path.parent.name
                or not isinstance(project, str) or not Path(project).is_absolute()):
            raise StateError("旧会话缺少有效的项目归属")
        return project

    def index_legacy_sessions(paths: set[Path]) -> set[Path]:
        unresolved = set()
        for path in sorted(paths):
            try:
                project = legacy_session_project(path)
            except FileNotFoundError:
                continue
            except (OSError, ValueError):
                unresolved.add(path)
                continue
            coordinator.register_requirement_session(path.parent.name, project)
        return unresolved

    def recover_pending(path: Path) -> None:
        journal = ReviewJournal(path, coordinator.review_committed)
        if not journal.pending.exists():
            return
        try:
            with file_lock(path):
                journal.recover()
        except (OSError, ValueError, TypeError, KeyError, AttributeError, sqlite3.Error) as exc:
            raise ToolError("recovery_pending: 请检查该会话的验收恢复记录和审计文件，勿重复验收。") from exc

    with file_lock(project_binding_lock):
        for pending in sessions_directory.glob("*/acceptance.pending.json"):
            try:
                recover_pending(pending.with_name("requirements.yml"))
            except ToolError:
                # Retry and report only when the affected session is used.
                continue
        registered = coordinator.requirement_session_keys()
        unresolved_sessions = index_legacy_sessions({
            path for path in sessions_directory.glob("*/requirements.yml")
            if path.parent.name not in registered
        })

    def project_path(project_root: str) -> Path:
        path = Path(project_root)
        if not path.is_absolute():
            raise ToolError("project_invalid: project_root 必须是绝对路径")
        root = path.resolve()
        if not root.is_dir():
            raise ToolError("project_invalid: 项目根目录不存在或不是目录")
        return root

    def check_session(document: dict, session_id: str, root: Path) -> None:
        try:
            require_session(document, session_id, root)
        except StateError as exc:
            raise ToolError("project_mismatch: 请核对 session_id 与原会话的 project_root。") from exc

    def read_requirements(
        session_id: str, project_root: str, *, create: bool = True,
    ) -> tuple[Path, Path, dict[str, Any]]:
        root = project_path(project_root)
        path = requirements_path(session_id)
        recover_pending(path)
        if not path.exists():
            if not create:
                raise ValueError("来源会话没有要求记录")
            if coordinator.requirement_session_project(path.parent.name) is not None and not path.is_file():
                raise ToolError("session_state_invalid: 已登记的会话要求文件缺失，请恢复文件")
            try:
                initialize_requirements(Namespace(
                    file=path,
                    session_id=session_id,
                    project_root=root,
                    command="init",
                ))
            except StateError:
                # Another request may have initialized it while we waited for the file lock.
                if not path.is_file():
                    raise
        document = load_workflow_requirements(path)
        check_session(document, session_id, root)
        try:
            coordinator.register_requirement_session(path.parent.name, str(root))
        except CoordinationError as exc:
            raise ToolError("project_mismatch: 请核对 session_id 与已登记的 project_root。") from exc
        return path, root, document

    def inspect_requirements(session_id: str, root: Path) -> ReadOnlyDocumentResult:
        path = requirements_path(session_id)
        if path.with_name("acceptance.pending.json").exists():
            raise ToolError("recovery_pending: 请用 workflow.bootstrap 恢复该会话，勿重复验收。")
        try:
            document = load_workflow_requirements(path)
        except FileNotFoundError:
            if coordinator.requirement_session_project(path.parent.name) is not None and not path.is_file():
                raise ToolError("session_state_invalid: 已登记的会话要求文件缺失，请恢复文件")
            if not path.is_file():
                return {"document": None, "revision": None, "task_reference_conflicts": []}
            # The same session may have initialized the file since the failed read.
            document = load_workflow_requirements(path)
        check_session(document, session_id, root)
        owner = coordinator.requirement_session_project(path.parent.name)
        if owner is not None and owner != str(root):
            raise ToolError("project_mismatch: 请核对 session_id 与已登记的 project_root。")
        view, conflicts = requirement_references(root, document)
        return {"document": view, "revision": requirements_revision(document), "task_reference_conflicts": conflicts}

    def requirement_references(root: Path, document: dict[str, Any]) -> tuple[dict[str, Any], list[dict]]:
        reviewed_requirements = []
        conflicts = []
        for item in document["requirements"]:
            if "task_ids" in item:
                resolved = []
                for reference in item["task_ids"]:
                    try:
                        task_id, candidates = coordinator.task_reference(str(root), reference)
                    except CoordinationError:
                        task_id, candidates = reference, {}
                        conflicts.append({"requirement_id": item["id"], "task_id": reference, "candidates": {}})
                    if candidates:
                        conflicts.append({"requirement_id": item["id"], "task_id": reference, "candidates": candidates})
                    resolved.append(task_id)
                item = {**item, "task_ids": resolved}
            reviewed_requirements.append(item)
        return {**document, "requirements": reviewed_requirements}, conflicts

    def blocked_tasks(root: Path, task_ids: list[str], proposed: dict) -> set[str]:
        selected = set(task_ids)
        blocked = set()
        current_key = session_key(proposed["session"]["id"])
        if unresolved_sessions:
            unresolved_sessions.intersection_update(index_legacy_sessions(unresolved_sessions))
            if unresolved_sessions:
                raise StateError("部分旧会话的项目归属无法确认，请恢复其要求文件后重试")
        for key in sorted(coordinator.requirement_session_keys(str(root))):
            path = sessions_directory / key / "requirements.yml"
            if key != current_key:
                recover_pending(path)
            try:
                document = proposed if key == current_key else load_valid(path, "requirements")
            except FileNotFoundError as exc:
                raise StateError("已登记的会话要求文件缺失，请恢复文件后重试验收") from exc
            session = document["session"]
            if session["project_root"] != str(root) or session_key(session["id"]) != key:
                raise StateError("项目的会话要求文件与登记归属不一致，无法确认任务验收范围")
            scoped = [item for item in document["requirements"] if item.get("scope") == "task"]
            if not scoped:
                continue
            view, conflicts = requirement_references(root, {"requirements": scoped})
            reviewed = {
                row["requirement_id"] for row in document["response_review"]["results"] if row["status"] == "met"
            }
            for conflict in conflicts:
                blocked.update(selected.intersection(conflict["candidates"].values()))
                # An unresolved qualified reference can still name one of the selected IDs.
                if not conflict["candidates"]:
                    blocked.update(selected.intersection([conflict["task_id"].rpartition("::")[2]]))
            for item in view["requirements"]:
                if item["id"] not in reviewed:
                    blocked.update(selected.intersection(item["task_ids"]))
        return blocked

    def knowledge_lock(root: Path) -> Path:
        return state_directory / "knowledge" / hashlib.sha256(str(root).encode()).hexdigest()

    observed_mirrors: set[str] = set()
    observation_lock = Lock()

    def observe_mirror(root: Path) -> bool:
        # Read-only requests may remember an existing mirror only in this server process.
        if not (root / ".doc-forest").is_dir():
            return False
        with observation_lock:
            observed_mirrors.add(knowledge_lock(root).name)
        return True

    def check_mirror(root: Path, *, remember: bool = False, initialize: bool = False) -> None:
        """Allow first use, but never replace a previously observed mirror during an outage."""
        mirror = root / ".doc-forest"
        marker = knowledge_lock(root).with_suffix(".mirror")
        if not observe_mirror(root):
            with observation_lock:
                if marker.stem in observed_mirrors:
                    raise ConfigError(f"森林镜像目录不可用: {mirror}")
            try:
                marker.stat()
            except FileNotFoundError:
                if mirror.is_symlink() or mirror.exists():
                    raise ConfigError(f"森林镜像目录不可用: {mirror}")
                if not initialize:
                    return
                mirror.mkdir(exist_ok=True)
            else:
                raise ConfigError(f"森林镜像目录不可用: {mirror}")
        if remember and not marker.exists():
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.touch()

    def knowledge_check(root: Path, session_id: str, selected: list[str], reasons: dict[str, dict[str, str]],
                        offset: int = 0, *, delivery: ExitStack | None = None,
                        offsets: dict[str, int] | None = None):
        root = root.resolve()
        resolutions = {}
        hints = {}
        notes: list[str] = []
        # Keep MCP writes out between reading the pending state, catalog and commit.
        guard = delivery if delivery is not None else ExitStack()
        guard.enter_context(file_lock(knowledge_lock(root)))
        try:
            try:
                pending = coordinator.pending_knowledge(str(root), session_id, selected)
            except CoordinationError as exc:
                raise ToolError(str(exc)) from exc
            for task_id, entries in reasons.items():
                if not isinstance(entries, dict) or not entries:
                    raise ToolError(
                        f"knowledge_reason_invalid: 任务 {task_id} 的原因必须是非空映射，"
                        "键为条目 ID、key 或类型，值为非空原因。"
                    )
                invalid = next((key for key, reason in entries.items()
                                if not isinstance(reason, str) or not reason.strip()), None)
                if invalid is not None:
                    raise ToolError(
                        f"knowledge_reason_invalid: 任务 {task_id} 中 {invalid!r} 的原因必须是非空字符串。"
                    )
                if task_id not in pending and not coordinator.resolved_task_exists(
                        str(root), task_id, session_id, selected):
                    raise ToolError(
                        f"knowledge_reason_invalid: 任务 {task_id} 不在待核对范围；"
                        "仅为待核对任务的条目 ID、key 或类型填写非空原因。"
                    )
            # Reasons for a task already resolved since the hint are accepted and ignored.
            reasons = {task_id: entries for task_id, entries in reasons.items() if task_id in pending}
            if pending and ForestChecker.config_missing(root):
                # The forest was disabled (configuration removed) after these tasks completed;
                # residual review state must not block delivery or acceptance.
                for task_id in pending:
                    resolutions[task_id] = "forest_disabled"
                hints = {}
            elif pending:
                config_error = forest_config_error(root)
                if config_error:
                    raise ToolError(f"knowledge_invalid: 请用 forest.validate 核查。{config_error}")
                try:
                    catalog = forest_knowledge.index(root)
                except (ValueError, OSError) as exc:
                    raise ToolError(f"knowledge_invalid: 请用 forest.validate 核查。{exc}") from exc
                for task_id, entries in pending.items():
                    deferred = isinstance(entries, dict) and "deferred" in entries
                    if deferred:
                        try:
                            baseline = json.loads(entries["deferred"])
                            forest_knowledge.validate_baseline(baseline)
                        except (ValueError, TypeError) as exc:
                            raise ToolError(
                                f"state_invalid: 任务 {task_id} 的延迟复核状态损坏，请检查任务记录。"
                            ) from exc
                        changed = entries.get("changed_paths")
                        criteria = entries.get("criteria")
                        if ("title" not in entries or "criteria" not in entries or "verification" not in entries
                                or not isinstance(entries["title"], str)
                                or not isinstance(entries["verification"], str)
                                or not isinstance(criteria, list) or not all(isinstance(item, str) for item in criteria)
                                or not isinstance(entries.get("stamps", {}), dict)
                                or not isinstance(entries.get("partial", False), bool)
                                or (changed is not None
                                    and (not isinstance(changed, list)
                                         or not all(isinstance(path, str) for path in changed)))):
                            raise ToolError(
                                f"state_invalid: 任务 {task_id} 的延迟复核状态损坏，请检查任务记录。"
                            )
                        if "materialized" in entries:
                            stored = entries.get("notes", [])
                            if not isinstance(stored, list) or not all(isinstance(note, str) for note in stored):
                                raise ToolError(
                                    f"state_invalid: 任务 {task_id} 的延迟复核状态损坏，请检查任务记录。"
                                )
                            notes.extend(note for note in stored
                                         if forest_knowledge.retained_note(note, baseline, catalog))
                            entries = entries["materialized"]
                        else:
                            # Completed while the forest was unreadable: derive the review once and keep it.
                            payload = entries
                            try:
                                entries, note = forest_knowledge.review_candidates(
                                    root, catalog, payload["title"], payload["deferred"],
                                    payload.get("changed_paths"), payload["criteria"],
                                    payload["verification"], stamps=payload.get("stamps"),
                                    partial=payload.get("partial", False),
                                )
                            except (ValueError, OSError) as exc:
                                raise ToolError(
                                    f"state_invalid: 任务 {task_id} 的延迟复核状态损坏，请检查任务记录。{exc}"
                                ) from exc
                            if note:
                                notes.append(note)
                            # Store even an empty result so later checks keep the completion-time view.
                            payload.update(materialized=entries, notes=[note] if note else [])
                            try:
                                coordinator.store_deferred_knowledge(str(root), task_id, json.dumps(payload),
                                                                     session_id)
                            except CoordinationError as exc:
                                raise ToolError(str(exc)) from exc
                    if not forest_knowledge.valid_pending(entries, allow_empty=deferred):
                        raise ToolError(f"state_invalid: 任务 {task_id} 的知识复核状态损坏，请检查任务记录。")
                    explained = reasons.get(task_id, {})
                    # Keep resolved positions as None so paging offsets survive updates between pages.
                    slots = forest_knowledge.outstanding(catalog, entries, True)
                    if explained:
                        # Accept reasons for items resolved since the hint, so a full retry stays valid.
                        known = {handle for key, value in entries.items()
                                 for handle in (value["checks"] if key in forest_knowledge.KINDS else [key])}
                        # A kind-only check may cite an existing entry ID of its kind, even if the
                        # check was already satisfied by an update since the hint.
                        kinds = {key for key, value in entries.items()
                                 if key in forest_knowledge.KINDS and key in value["checks"]}
                        cited = {key for key in explained.keys() - known
                                 if key in catalog.rows and catalog.rows[key]["kind"] in kinds}
                        if explained.keys() - known - cited:
                            raise ToolError(
                                "knowledge_reason_invalid: 请使用待核对的条目 ID 或返回的 key；"
                                "仅按类型整体核对的条目可用类型名。"
                            )
                        def settled(item):
                            return ((item.get("id") or item.get("key") or item["kind"]) in explained
                                    or ("id" not in item and "key" not in item
                                        and any(catalog.rows[key]["kind"] == item["kind"] for key in cited)))
                        slots = [None if item is not None and settled(item) else item for item in slots]
                    start = offsets.get(task_id, offset) if offsets else offset
                    hint = review_hint(slots, start)
                    if hint:
                        hints[task_id] = hint
                    else:
                        resolutions[task_id] = json.dumps(explained, ensure_ascii=False) if explained else "updated"
        except sqlite3.Error as exc:
            raise ToolError(f"state_busy: 状态库暂时不可用，请稍后重试。{exc}") from exc
        finally:
            if delivery is None:
                guard.close()
        return hints, resolutions, list(dict.fromkeys(notes))

    def review_hint(slots, offset=0):
        def collect(start):
            shown, pos = [], start
            while pos < len(slots) and len(shown) < 3:
                if slots[pos] is not None:
                    shown.append(slots[pos])
                pos += 1
            while pos < len(slots) and slots[pos] is None:
                pos += 1
            return shown, pos

        shown, pos = collect(max(0, offset))
        if not shown and offset > 0:
            # A stale or out-of-range offset must not hide unresolved items before it.
            shown, pos = collect(0)
        if not shown:
            return None
        hint = {"items": shown}
        if pos < len(slots):
            hint["next_offset"] = pos
        return hint

    def delivery_review(
        project: str, session_id: str, project_root: str, revision: str | None,
        results: list[dict[str, Any]], task_ids: list[str] | None, evidence: str, *, cleanup: bool,
        knowledge_unchanged: dict[str, dict[str, str]] | None = None,
    ) -> tuple[bool, list[str], dict]:
        with file_lock(project_binding_lock), ExitStack() as delivery:
            root = project_path(project_root)
            if coordinator.project_key(project) != str(root):
                raise ToolError("project_mismatch: 请先恢复会话并使用返回的项目根目录")
            if isinstance(revision, str):
                revision = revision.strip() or None
            passed = all(result.get("status") != "unmet" for result in results)
            accepting = bool(passed and task_ids and evidence.strip())
            if revision is None:
                # Reject a missing revision for an existing requirements file before the knowledge gate.
                recover_pending(requirements_path(session_id))
                current = inspect_requirements(session_id, root)
                if current["revision"] is not None:
                    raise ToolError(REVISION_REQUIRED)
            # Tasks from other sessions join the check only when accepting or when an unmet
            # review names them; a plain review checkpoint stays scoped to its own session.
            scope = list(task_ids or []) if accepting or not passed else []
            hints, resolutions, notes = knowledge_check(root, session_id, scope,
                                                        knowledge_unchanged or {}, delivery=delivery)
            if hints and passed:
                raise ToolError("knowledge_review_required: 请用 knowledge.upsert 维护相关条目，"
                                "未变更则在 workflow.checkpoint 或 tasks.accept 传 knowledge_unchanged={任务ID: {条目ID、key或类型: 原因}}。"
                                "重试时一并提交所有原因。\n"
                                + json.dumps(hints, ensure_ascii=False)
                                + "".join(f"\n{note}" for note in notes))
            if revision is None:
                _, _, initial = read_requirements(session_id, project_root)
                if initial["requirements"]:
                    raise ToolError(REVISION_REQUIRED)
                revision = requirements_revision(initial)
            cleaned = []
            journal = ReviewJournal(requirements_path(session_id), coordinator.review_committed)

            @contextmanager
            def accept_review(proposed: dict):
                try:
                    blocked = blocked_tasks(root, task_ids, proposed)
                except (StateError, YamlError) as exc:
                    raise ToolError("session_state_invalid: 请检查并恢复项目已登记的会话要求文件后再验收。") from exc
                try:
                    receipt = (journal.path.parent.name, journal.operation["operation_id"])
                    with coordinator.acceptance(project, task_ids, evidence, cleanup=cleanup, blocked=blocked,
                                                receipt=receipt, resolutions=resolutions,
                                                session_id=session_id) as removed:
                        journal.stage(dump_yaml(proposed))
                        yield
                        cleaned.extend(removed)
                except CoordinationError as exc:
                    raise ToolError(str(exc)) from exc
                except sqlite3.Error as exc:
                    raise ToolError("acceptance_rolled_back: 验收事务已回滚，请检查数据库状态。") from exc

            @contextmanager
            def resolve_review(_):
                try:
                    with coordinator.knowledge_review(str(root), resolutions, session_id):
                        yield
                except CoordinationError as exc:
                    raise ToolError(str(exc)) from exc
                except sqlite3.Error as exc:
                    raise ToolError(f"state_busy: 状态库暂时不可用，请稍后重试。{exc}") from exc

            context = accept_review if accepting else (resolve_review if resolutions else None)
            review = review_current_requirements(
                session_id, project_root, results, revision,
                write_context=context,
                journal=journal if accepting else None,
            )
            warnings = {"warning": review["warning"]} if "warning" in review else {}
            if notes:
                warnings["warning"] = "；".join(filter(None, [warnings.get("warning"), *notes]))
            if hints:
                warnings["knowledge_review"] = hints
            return passed, cleaned, warnings

    @server.tool(name="tasks.add", structured_output=True)
    def add_task(
        project: str,
        title: str,
        acceptance_criteria: list[str],
        dependencies: list[str] | None = None,
        write_scope: str = "",
        agent: str | None = None,
        session_id: str | None = None,
    ) -> TaskCreated:
        """Add a task. For immediate work pass agent and session_id to claim atomically.
        No separate tasks.claim is needed. On claim failure no task is created."""
        immediate = agent is not None or session_id is not None
        if immediate and not (agent and agent.strip() and session_id and session_id.strip()):
            raise ToolError("claim_arguments: tasks.add 需要同时提供非空 agent 和 session_id")
        root = review_root(project) if immediate else None

        def create(baseline: str | None) -> str:
            try:
                return coordinator.add_task(
                    project, title, acceptance_criteria, dependencies, write_scope,
                    agent=agent, session_id=session_id, knowledge_state=baseline,
                )
            except CoordinationError as exc:
                raise ToolError(str(exc)) from exc

        if root is not None:
            # Hold the knowledge lock so the scan and the claim see the same catalog state.
            with file_lock(knowledge_lock(root)):
                baseline, warning = claim_baseline(root)
                task_id = create(baseline)
        else:
            warning = None
            task_id = create(None)
        result: TaskCreated = {"task_id": task_id}
        if immediate:
            result["claimed"] = True
        if warning:
            result["warning"] = warning
        return result

    def review_root(project: str) -> Path | None:
        root = Path(coordinator.project_key(project))
        if not root.is_absolute():
            return None
        root = root.resolve()
        return None if ForestChecker.config_missing(root) else root

    def forest_config_error(root: Path) -> str | None:
        try:
            ForestChecker(root)
            check_mirror(root, remember=True)
        except (ConfigError, OSError) as exc:
            return str(exc)
        return None

    def claim_baseline(root: Path) -> tuple[str | None, str | None]:
        try:
            error = forest_config_error(root)
            if error:
                raise ValueError(error)
            return forest_knowledge.review_baseline(root), None
        except (OSError, ValueError) as exc:
            # A broken document must not prevent claiming the task that repairs it.
            warning = f"knowledge_invalid: 无法记录初始版本，请用 forest.validate 核查。{exc}"
            return UNKNOWN_KNOWLEDGE_BASELINE, warning

    def claim_with_baseline(project: str, agent: str, session_id: str, task_id: str | None = None):
        root = review_root(project)
        if root is None:
            return coordinator.claim_result(project, agent, session_id, task_id=task_id)
        result = coordinator.claim_result(project, agent, session_id, task_id=task_id, defer_snapshot=True)
        if result is not None:
            return result
        with file_lock(knowledge_lock(root)):
            # Recheck eligibility atomically after the expensive scan, against the same catalog.
            baseline, warning = claim_baseline(root)
            result = coordinator.claim_result(project, agent, session_id, task_id=task_id, knowledge_state=baseline)
        if warning and result["task_id"]:
            result["warning"] = warning
        return result

    @server.tool(name="tasks.claim", structured_output=True)
    def claim(project: str, task_id: str, agent: str, session_id: str) -> ClaimResult:
        """Claim a specified task, or return a null task_id with the reason."""
        return claim_with_baseline(project, agent, session_id, task_id)

    @server.tool(name="tasks.claim_next", structured_output=True)
    def claim_next(project: str, agent: str, session_id: str) -> ClaimResult:
        """Return the agent's active task or claim the next eligible task by ID order."""
        return claim_with_baseline(project, agent, session_id)

    @server.tool(name="tasks.heartbeat", structured_output=True)
    def heartbeat(project: str, agent: str, task_id: str, session_id: str) -> OperationResult:
        """Renew the lease on a task claimed by this agent and session."""
        with lease_errors():
            coordinator.heartbeat(project, agent, task_id, session_id)
        return {"ok": True}

    def task_criteria(task: dict[str, Any]) -> list[str]:
        try:
            criteria = json.loads(task["acceptance_criteria"])
        except (ValueError, TypeError) as exc:
            raise ToolError(f"state_invalid: 任务验收条件无法解析。{exc}") from exc
        if not isinstance(criteria, list) or not all(isinstance(item, str) for item in criteria):
            raise ToolError("state_invalid: 任务验收条件格式无效。")
        return criteria

    @server.tool(name="tasks.complete", structured_output=True)
    def complete(
        project: str, agent: str, task_id: str, verification: str, session_id: str,
        changed_paths: list[str] | str | None = None,
    ) -> CompletionResult:
        """Mark done. Optional project-relative changed_paths isolates concurrent edits.
        Resolve knowledge_review via knowledge.upsert or explain unchanged items at workflow.checkpoint or tasks.accept."""
        if isinstance(changed_paths, str):
            changed_paths = [changed_paths]
        if changed_paths is not None:
            try:
                forest_knowledge.validate_changed_paths(changed_paths)
            except (ValueError, OSError) as exc:
                raise ToolError(f"knowledge_invalid: 请核对 changed_paths。{exc}") from exc
        try:
            root = coordinator.project_key(project)
            task = coordinator.knowledge_baseline(root, task_id, session_id, agent)
            claim = task["claim_id"] if task else coordinator.claim_token(root, task_id, session_id)
        except sqlite3.Error as exc:
            raise ToolError(f"state_busy: 状态库暂时不可用，请稍后重试。{exc}") from exc
        # A task claimed before baselines existed is reviewed against the state at completion.
        baseline = task["knowledge_state"] if task and task["knowledge_state"] is not None \
            else UNKNOWN_KNOWLEDGE_BASELINE
        pending = {}
        review = None
        warning = ""
        catalog = None
        forest_disabled = False
        if task:
            if not Path(root).is_absolute() or ForestChecker.config_missing(Path(root)):
                # The project disabled its forest after the claim; there is nothing to review.
                forest_disabled = True
            else:
                config_error = forest_config_error(Path(root))
                if config_error:
                    warning = f"knowledge_invalid: 已完成，知识复核延迟到森林恢复后交付时检查。请用 forest.validate 核查。{config_error}"
                else:
                    try:
                        catalog = forest_knowledge.index(Path(root))
                    except (ValueError, OSError) as exc:
                        # A broken document must not prevent completing the task that repairs it.
                        warning = f"knowledge_invalid: 已完成，知识复核延迟到森林恢复后交付时检查。请用 forest.validate 核查。{exc}"
        if catalog is not None:
            criteria = task_criteria(task)
            try:
                pending, warning = forest_knowledge.review_candidates(
                    Path(root), catalog, task["title"], baseline, changed_paths,
                    criteria, verification,
                )
                review = review_hint(forest_knowledge.outstanding(catalog, pending, True))
            except ValueError as exc:
                raise ToolError(f"state_invalid: {exc}") from exc
        # Defer review with the claim baseline when the forest is unreadable.
        state = json.dumps(pending) if pending else None
        if task and catalog is None and not forest_disabled:
            criteria = task_criteria(task)
            payload = {"deferred": baseline, "title": task["title"], "criteria": criteria,
                       "verification": verification, "changed_paths": changed_paths}
            try:
                before = json.loads(baseline)
                forest_knowledge.validate_baseline(before)
            except (ValueError, TypeError) as exc:
                raise ToolError(f"state_invalid: {exc}") from exc
            if changed_paths is None and not before.get("unknown") and "incomplete" in before:
                # Freeze readable projects now. An offline root would make every file look deleted.
                try:
                    # Probe a directory entry: stat(root) alone can succeed without search permission.
                    (Path(root) / ".doc-forest.yml").lstat()
                    stamps, partial = forest_knowledge.source_stamps(Path(root), before["paths"])
                    payload.update(stamps=stamps, partial=partial)
                except OSError:
                    payload["partial"] = bool(before["paths"])
            state = json.dumps(payload, ensure_ascii=False)
        with lease_errors():
            coordinator.complete(project, agent, task_id, verification, session_id,
                                 knowledge_state=state, claim=claim)
        result: CompletionResult = {"ok": True}
        if review:
            result["knowledge_review"] = {task_id: review}
        if warning:
            result["warning"] = warning
        return result

    @server.tool(name="tasks.release", structured_output=True)
    def release(project: str, agent: str, task_id: str, session_id: str, reason: str) -> OperationResult:
        """Return a leased task to blocked todo while waiting for a user or outside dependency."""
        try:
            claim = coordinator.claim_token(coordinator.project_key(project), task_id, session_id)
        except sqlite3.Error as exc:
            raise ToolError(f"state_busy: 状态库暂时不可用，请稍后重试。{exc}") from exc
        if claim is None:
            raise ToolError(LEASE_LOST_MESSAGE)
        with lease_errors():
            coordinator.release(project, agent, task_id, session_id, reason, claim=claim)
        return {"ok": True}

    @server.tool(name="tasks.set_blocked", structured_output=True)
    def set_blocked(project: str, task_id: str, reason: str | None = None) -> OperationResult:
        """Mark a todo or working task blocked, or clear the block when no reason is given."""
        coordinator.set_blocked(project, task_id, reason)
        return {"ok": True}

    @server.tool(name="tasks.accept", structured_output=True)
    def accept(
        project: str, task_ids: list[str], evidence: str, session_id: str, project_root: str,
        revision: str, requirement_results: list[dict[str, Any]],
        knowledge_unchanged: dict[str, dict[str, str]] | None = None,
    ) -> OperationResult:
        """Accept done tasks with evidence, revision and requirement results.
        knowledge_unchanged explains reviewed knowledge items that need no further change."""
        if not task_ids or not evidence.strip():
            raise ToolError("acceptance_invalid: 验收需要明确的任务范围和非空 evidence（验证、提交短哈希或用户原话）")
        if not isinstance(revision, str) or not revision.strip():
            raise ToolError(REVISION_REQUIRED)
        revision = revision.strip()
        passed, _, warnings = delivery_review(
            project, session_id, project_root, revision, requirement_results, task_ids, evidence, cleanup=False,
            knowledge_unchanged=knowledge_unchanged,
        )
        if not passed:
            raise ToolError("review_unmet: 要求复核未通过，请先解决未满足项再验收。")
        return {"ok": True, **warnings}

    @server.tool(name="tasks.clean_accepted", structured_output=True)
    def clean_accepted(project: str) -> RemovedResult:
        """Delete accepted tasks and their dependency links, recording one cleanup event."""
        return {"removed": coordinator.clean_accepted(project)}

    @server.tool(name="tasks.list", annotations=READ_ONLY, structured_output=True)
    def list_tasks(project: str, after: str = "", limit: int = PAGE_SIZE, active: bool = False) -> TasksResult:
        """List tasks for a project, paged, optionally only active ones."""
        tasks = coordinator.tasks(project, limit=page_limit(limit) + 1, after=after, active=active)
        return {"tasks": tasks[:limit], "next_after": next_page(tasks, limit)}

    @server.tool(name="questions.ask", structured_output=True)
    def ask_question(
        project: str,
        session_id: str,
        question: str,
        scope: str = "session",
        kind: str = "context",
        reason: str = "",
        context: str = "",
        requirement_ids: list[str] | None = None,
    ) -> QuestionCreated:
        """Record a user question with its reason, context and relevant session requirement IDs."""
        if scope != "session" or not session_id.strip():
            raise ValueError("新问题必须归入当前会话")
        return {"question_id": coordinator.ask_question(
            project, session_id, question, scope, kind, reason, context, requirement_ids,
        )}

    @server.tool(name="questions.answer", structured_output=True)
    def answer_question(project: str, question_id: str, answer: str, session_id: str | None = None) -> OperationResult:
        """Omitting the session is supported only for legacy project-scoped questions."""
        coordinator.answer_question(project, question_id, answer, session_id)
        return {"ok": True}

    @server.tool(name="questions.apply", structured_output=True)
    def apply_question(project: str, session_id: str, question_id: str) -> OperationResult:
        """Mark an answered decision after implementing it in a requirement, task or action."""
        coordinator.apply_question(project, session_id, question_id)
        return {"ok": True}

    @server.tool(name="questions.list", annotations=READ_ONLY, structured_output=True)
    def list_questions(
        project: str, session_id: str, after: str = "", limit: int = PAGE_SIZE, pending: bool = False,
    ) -> QuestionsResult:
        """List this session's questions for a project, paged, optionally only pending ones."""
        questions = coordinator.questions(project, session_id, after=after, limit=page_limit(limit) + 1, pending=pending)
        return {"questions": questions[:limit], "next_after": next_page(questions, limit)}

    @server.tool(name="events.list", annotations=READ_ONLY, structured_output=True)
    def list_events(project: str, after: int = 0, limit: int = PAGE_SIZE) -> EventsResult:
        """List workflow events for a project after a cursor, paged."""
        events = coordinator.events(project, after=after, limit=page_limit(limit) + 1)
        return {"events": events[:limit], "next_after": next_page(events, limit, "sequence")}

    @server.tool(name="workflow.status", annotations=READ_ONLY, structured_output=True)
    def status(project: str, session_id: str = "", task_after: str = "") -> StatusResult:
        """Show workflow status for a project and optional session."""
        tasks = list_tasks(project, after=task_after)
        return {
            "project": coordinator.project_key(project),
            "service_version": server.version,
            "tasks": tasks["tasks"],
            "next_task_after": tasks["next_after"],
            "open_questions": coordinator.open_question_count(project, session_id),
        }

    @server.tool(name="workflow.bind_project", structured_output=True)
    def bind_project(project_root: str, legacy_aliases: list[str]) -> AliasResult:
        """Unify explicitly identified legacy project keys. Returns the old-to-new ID mappings."""
        root = str(project_path(project_root))
        with file_lock(project_binding_lock):
            return {"project": root, "relocated_ids": coordinator.bind_project(root, legacy_aliases)}

    def bootstrap_root(project: str, project_root: str) -> Path:
        root = project_path(project_root)
        if coordinator.project_key(project) != str(root):
            raise ValueError("会话恢复不绑定项目别名。请使用规范根目录，或核实归属后调用 workflow.bind_project")
        return root

    def bootstrap_view(project: str, session_id: str, task_after: str, question_after: str) -> BootstrapView:
        questions = list_questions(project, session_id, after=question_after, pending=True)
        tasks = list_tasks(project, after=task_after, active=True)
        notice = update_notice() if update_notice else None
        return {
            **({"update_notice": notice} if notice else {}),
            "project": project,
            "service_version": server.version,
            "tasks": tasks["tasks"],
            "next_task_after": tasks["next_after"],
            "next_question_after": questions["next_after"],
            "open_questions": [question for question in questions["questions"] if question["status"] == "open"],
            "unapplied_decisions": [
                question for question in questions["questions"]
                if question["kind"] == "decision" and question["status"] == "answered"
            ],
        }

    @server.tool(name="workflow.bootstrap", structured_output=True)
    def bootstrap(
        project: str, session_id: str, project_root: str, task_after: str = "", question_after: str = "",
    ) -> BootstrapResult:
        """Load current session state and initialize its requirements file if needed."""
        root = bootstrap_root(project, project_root)
        _, _, document = read_requirements(session_id, str(root))
        view, conflicts = requirement_references(root, document)
        return {
            **bootstrap_view(str(root), session_id, task_after, question_after),
            "requirements": view,
            "revision": requirements_revision(document),
            "task_reference_conflicts": conflicts,
        }

    @server.tool(name="workflow.bootstrap_readonly", annotations=READ_ONLY, structured_output=True)
    def bootstrap_readonly(
        project: str, session_id: str, project_root: str, task_after: str = "", question_after: str = "",
    ) -> ReadOnlyBootstrapResult:
        """Read current session state without initializing it. Use this for routine session recovery."""
        root = bootstrap_root(project, project_root)
        requirements = inspect_requirements(session_id, root)
        return {
            **bootstrap_view(str(root), session_id, task_after, question_after),
            "requirements": requirements["document"],
            "revision": requirements["revision"],
            "task_reference_conflicts": requirements["task_reference_conflicts"],
        }

    @server.tool(name="workflow.checkpoint", structured_output=True)
    def checkpoint(
        project: str,
        session_id: str,
        task_ids: list[str] | None = None,
        user_evidence: str = "",
        project_root: str | None = None,
        requirement_results: list[dict[str, Any]] | None = None,
        revision: str | None = None,
        knowledge_unchanged: dict[str, dict[str, str]] | None = None,
        knowledge_offset: int = 0,
        knowledge_offsets: dict[str, int] | None = None,
    ) -> CheckpointResult:
        """For delivery supply project_root, requirement_results and user_evidence; pass revision when submitting
        requirement_results, checking tasks for acceptance (task_ids with user_evidence), or reviewing an existing
        session's requirements. Status checks with only task_ids or paging need no revision.
        knowledge_unchanged maps task IDs to {id, key or kind: reason}.
        For paging use knowledge_offset, or knowledge_offsets {task_id: next_offset} when tasks have different offsets."""
        if isinstance(revision, str):
            revision = revision.strip() or None
        if knowledge_offset < 0 or any(value < 0 for value in (knowledge_offsets or {}).values()):
            raise ToolError("knowledge_offset_invalid: 请传非负偏移量。")
        requirements_passed = None
        cleaned = []
        warnings = {}
        if (project_root is not None or requirement_results is not None or revision is not None
                or knowledge_unchanged or (task_ids and user_evidence.strip())):
            if knowledge_offset or any((knowledge_offsets or {}).values()):
                raise ToolError("knowledge_offset_invalid: 仅状态检查支持知识分页。")
            if project_root is None or requirement_results is None:
                raise ToolError("review_arguments_required: 交付检查需要 project_root 和本轮 requirement_results。")
            if not revision and (requirement_results or task_ids or user_evidence.strip()):
                raise ToolError(REVISION_REQUIRED)
            requirements_passed, cleaned, warnings = delivery_review(
                project, session_id, project_root, revision or None, requirement_results, task_ids, user_evidence,
                cleanup=True, knowledge_unchanged=knowledge_unchanged,
            )
        else:
            try:
                hints, _, notes = knowledge_check(Path(coordinator.project_key(project)), session_id,
                                                  task_ids or [], {}, knowledge_offset, offsets=knowledge_offsets)
            except ToolError as exc:
                # Session recovery must still return tasks and questions.
                warnings["warning"] = str(exc)
            else:
                if notes:
                    warnings["warning"] = "；".join(notes)
                if hints:
                    warnings["knowledge_review"] = hints
        questions = list_questions(project, session_id, pending=True)
        tasks = list_tasks(project)
        return {
            "tasks": tasks["tasks"],
            "next_task_after": tasks["next_after"],
            "next_question_after": questions["next_after"],
            "open_questions": [question for question in questions["questions"] if question["status"] == "open"],
            "unapplied_decisions": [
                question for question in questions["questions"]
                if question["kind"] == "decision" and question["status"] == "answered"
            ],
            "cleaned": cleaned,
            "requirements_passed": requirements_passed,
            **warnings,
        }

    @server.tool(name="requirements.list", structured_output=True)
    def list_requirements(session_id: str, project_root: str) -> DocumentResult:
        """Load requirements, initializing or registering the session if needed."""
        _, root, document = read_requirements(session_id, project_root)
        view, conflicts = requirement_references(root, document)
        return {"document": view, "revision": requirements_revision(document), "task_reference_conflicts": conflicts}

    @server.tool(name="requirements.list_readonly", annotations=READ_ONLY, structured_output=True)
    def list_requirements_readonly(session_id: str, project_root: str) -> ReadOnlyDocumentResult:
        """Read existing requirements and their revision without creating or registering state."""
        return inspect_requirements(session_id, project_path(project_root))

    @server.tool(name="requirements.inherit", structured_output=True)
    def inherit(
        session_id: str, project_root: str, source_session_id: str, source_item_id: str, user_evidence: str,
    ) -> MutationResult:
        """Explicitly carry an active requirement or answered decision forward without importing its review."""
        if session_id == source_session_id or not user_evidence.strip():
            raise ValueError("需要其他来源会话和用户明确沿用的依据")
        with file_lock(project_binding_lock):
            path, root, _ = read_requirements(session_id, project_root)
            entry = {}
            if source_item_id.startswith("REQ-"):
                _, _, source = read_requirements(source_session_id, project_root, create=False)
                entry = next((item for item in source["requirements"] if item["id"] == source_item_id), None)
                if entry is None:
                    raise ValueError("来源会话没有这条有效要求")
                text, polarity = entry["text"], entry.get("polarity")
            else:
                question = coordinator.source_question(str(root), source_session_id, source_item_id)
                text, polarity = f"{question['question']}\n已确认：{question['answer']}", None
            result = upsert_requirement(Namespace(
                file=path, session_id=session_id, project_root=root, command="upsert", id=None,
                text=text, polarity=polarity, scope=entry.get("scope"), task_id=entry.get("task_ids"),
                expires_when=entry.get("expires_when"),
                source_quote=inheritance_quote(source_session_id, source_item_id, user_evidence), inherited=True,
            ))
        return {"result": result}

    @server.tool(name="requirements.upsert", structured_output=True)
    def upsert(
        session_id: str,
        project_root: str,
        text: str,
        requirement_id: str | None = None,
        polarity: str | None = None,
        scope: str | None = None,
        task_ids: list[str] | None = None,
        source_quote: str | None = None,
        expires_when: str | None = None,
    ) -> MutationResult:
        """Save a requirement. Use result.revision for checkpoint. Nonempty task_ids implies task scope with default expiration."""
        if task_ids and scope is None:
            scope = "task"
        if task_ids and scope != "task":
            raise ToolError("requirement_scope_invalid: task_ids 只适用于 scope=task。")
        if scope == "task" and (task_ids == [] or (requirement_id is None and task_ids is None)):
            raise ToolError("requirement_task_ids_required: task 范围至少需要一个关联任务，请提供 task_ids。")
        if requirement_id is None and scope == "task" and expires_when is None:
            expires_when = DEFAULT_TASK_EXPIRATION
        path, root, _ = read_requirements(session_id, project_root)
        with file_lock(project_binding_lock):
            result = upsert_requirement(Namespace(
                file=path,
                session_id=session_id,
                project_root=root,
                command="upsert",
                id=requirement_id,
                text=text,
                polarity=polarity,
                scope=scope,
                task_id=task_ids,
                source_quote=source_quote,
                expires_when=expires_when,
                default_task_expiration=DEFAULT_TASK_EXPIRATION,
            ))
        return {"result": result}

    @server.tool(name="requirements.remove", structured_output=True)
    def remove(session_id: str, project_root: str, requirement_id: str) -> MutationResult:
        """Remove a requirement from the project by its ID."""
        path, root, _ = read_requirements(session_id, project_root)
        with file_lock(project_binding_lock):
            result = remove_requirement(Namespace(
                file=path,
                session_id=session_id,
                project_root=root,
                command="remove",
                id=requirement_id,
            ))
        return {"result": result}

    def review_current_requirements(
        session_id: str,
        project_root: str,
        results: list[dict[str, Any]],
        revision: str,
        *,
        write_context: Callable | None = None,
        journal: ReviewJournal | None = None,
    ) -> dict[str, Any]:
        if not revision.strip():
            raise ToolError(
                "revision_required: 请用 requirements.list_readonly 获取当前 revision。"
                "新会话可用 workflow.bootstrap 初始化。"
            )
        path, root, document = read_requirements(session_id, project_root)
        _, conflicts = requirement_references(root, document)
        if conflicts:
            raise ToolError("task_reference_conflict: 请在 requirements.list_readonly 查看 task_reference_conflicts")
        try:
            return review_requirements(
                Namespace(
                    file=path,
                    session_id=session_id,
                    project_root=root,
                    command="review",
                    review_journal=journal,
                    revision=revision,
                    results=json.dumps(results, ensure_ascii=False),
                ),
                write_context=write_context,
            )
        except RevisionMismatch as exc:
            raise ToolError(
                "revision_mismatch: 会话要求已变更或 revision 不匹配。"
                "请用 requirements.list_readonly 重新读取当前要求及 revision，核对证据后提交。"
            ) from exc
        except StateError as exc:
            raise ToolError(f"review_invalid: {exc}。请核对 requirements.list_readonly 后修正本轮复核。") from exc

    @server.tool(name="requirements.review", structured_output=True)
    def review(session_id: str, project_root: str, results: list[dict[str, Any]], revision: str) -> MutationResult:
        """Record review results for requirements at a given revision."""
        with file_lock(project_binding_lock):
            return {"result": review_current_requirements(session_id, project_root, results, revision)}

    history_lock = Lock()

    @lru_cache(maxsize=128)
    def task_history(
        root: Path, session_id: str, task_id: str, claim: str | None,
    ) -> forest_knowledge.DeliveryHistory:
        return forest_knowledge.DeliveryHistory()

    def history_scope(root: Path, session_id: str, task_id: str):
        if not session_id and not task_id:
            return None, None
        if not session_id.strip() or not task_id.strip():
            raise ToolError("knowledge_scope_invalid: 请同时提供 session_id 和 task_id")
        try:
            claim = coordinator.claim_token(str(root), task_id, session_id)
        except sqlite3.Error as exc:
            raise ToolError(f"state_busy: 状态库暂时不可用，请稍后重试。{exc}") from exc
        with history_lock:
            return task_history(root, session_id, task_id, claim), claim

    def knowledge_history(root: Path, session_id: str, task_id: str):
        return history_scope(root, session_id, task_id)[0]

    def knowledge_guidance(report: dict[str, Any], *, compact: bool = False) -> ReportResult:
        guidance = {}
        if report.get("first_tests"):
            guidance["first_tests"] = report["first_tests"]
            hint = "按行段局部读，先测指定及新增用例。"
            if report.get("test_ranges"):
                hint += "test_ranges 对应首个测试文件。"
            if any(path.endswith(".py") for path in report["first_tests"]):
                hint += "pytest 用 --tb=short。"
            guidance["test_hint"] = hint
        if hits := report.get("knowledge"):
            hint = "完整条目无需重读。" if any(not hit["truncated"] for hit in hits) else ""
            if any(hit["truncated"] for hit in hits):
                hint += "截断条目用 knowledge.read(entry_id=…) 补全。"
            if "knowledge_next" in report:
                hint += "仍有下一页。"
            guidance["knowledge_hint"] = hint
            if compact:
                report["knowledge"] = [
                    {k: v for k, v in hit.items() if k not in ("path", "line", "match") and not (k == "truncated" and v is False)}
                    for hit in hits
                ]
        return {"report": {**guidance, **report}}

    @server.tool(name="forest.locate", structured_output=True)
    def locate(
        project_root: str,
        task: str,
        keywords: list[str] | None = None,
        paths: list[str] | None = None,
        max_results: int | None = None,
        no_cache: bool = False,
        knowledge_limit: int = 3,
        knowledge_offset: int = 0,
        session_id: str = "", task_id: str = "",
        details: bool = False,
    ) -> ReportResult:
        """Skip if code, tests and rules are known. One main location, optional alternative_paths. Set max_results to expand. Start with first_tests. Pass session_id and task_id for deduplication, knowledge_limit=0 for code only."""
        root = project_path(project_root)
        cache_key = hashlib.sha256(str(root).encode("utf-8")).hexdigest()
        cache_path = state_directory / "cache" / f"{cache_key}.sqlite"
        # A cache can only be evicted after another reader closes its SQLite connection.
        lock = nullcontext() if no_cache else file_lock(cache_path.parent / "retention")
        with lock, forest_config_errors():
            report = find_context(
                root, task, keywords=keywords or [], anchors=paths or [], max_results=max_results,
                use_cache=not no_cache, cache_path=cache_path,
                knowledge_limit=knowledge_limit, knowledge_offset=knowledge_offset,
                knowledge_history=knowledge_history(root, session_id, task_id),
            )
            try:
                check_mirror(root, remember=not no_cache)
            except (ConfigError, OSError) as exc:
                if knowledge_limit:
                    report["knowledge_error"] = str(exc)
            if not no_cache:
                if cache_path.is_file():
                    cache_path.touch()
                prune_cache(cache_path.parent, time.time())
        if not details:
            # Keep actionable paths, evidence and warnings. Omit echoed input and routine diagnostics.
            for key in ("task", "keywords", "cache", "schema_version", "limitations", "navigation"):
                report.pop(key)
            report["scan"] = {key: report["scan"][key] for key in (
                "truncated", "skipped_large_files", "skipped_binary_files", "omitted_candidates",
            ) if report["scan"][key]}
            report = {key: value for key, value in report.items() if value or key == "locations"}
            if report.get("first_tests"):
                report.pop("related_tests", None)
            for item in report["locations"] + report.get("related_tests", []):
                del item["score"], item["matches"], item["reasons"]
                lines = item.pop("lines")
                if lines and not item.get("definitions"):
                    item["lines"] = [row["line"] for row in lines]
        return knowledge_guidance(report, compact=not details)

    @server.tool(name="forest.locate_readonly", annotations=READ_ONLY, structured_output=True)
    def locate_readonly(
        project_root: str,
        task: str,
        keywords: list[str] | None = None,
        paths: list[str] | None = None,
        max_results: int | None = None,
        knowledge_limit: int = 3,
        knowledge_offset: int = 0,
        session_id: str = "", task_id: str = "",
        details: bool = False,
    ) -> ReportResult:
        """Skip if code, tests and rules are known. Locate without disk cache. Set max_results to expand beyond the top result. Start with first_tests. Pass session_id and task_id for deduplication, details=true for diagnostics."""
        return locate(project_root, task, keywords, paths, max_results, no_cache=True,
                      knowledge_limit=knowledge_limit, knowledge_offset=knowledge_offset,
                      session_id=session_id, task_id=task_id, details=details)

    def knowledge_root(project_root: str, *, writing: bool = False) -> Path:
        with forest_config_errors():
            root = ForestChecker(project_path(project_root)).root
        try:
            check_mirror(root, remember=writing)
        except (ConfigError, OSError) as exc:
            raise ToolError(f"knowledge_invalid: 请用 forest.validate 核查。{exc}") from exc
        return root

    @server.tool(name="knowledge.read", annotations=READ_ONLY, structured_output=True)
    def read_knowledge(
        project_root: str, entry_id: str = "", task: str = "", limit: int = 3, offset: int = 0,
        kind: str = "", session_id: str = "", task_id: str = "",
    ) -> ReportResult:
        """Use entry_id for the full record and revision, or task with optional kind to search without code."""
        root = knowledge_root(project_root)
        history = knowledge_history(root, session_id, task_id)
        try:
            if bool(entry_id) == bool(task.strip()):
                raise ValueError("请指定 entry_id 或 task 中的一项")
            if entry_id and kind:
                raise ValueError("kind 仅用于按任务检索")
            if entry_id:
                row = forest_knowledge.read(root, entry_id)
                if history is not None:
                    history.remember(row)
                return {"report": row}
            return knowledge_guidance(forest_knowledge.search(root, task, [], [], [], limit, offset, kind, history))
        except (ValueError, OSError) as exc:
            raise ToolError(f"knowledge_invalid: {exc}") from exc

    @server.tool(name="knowledge.upsert", structured_output=True)
    def write_knowledge(
        project_root: str, kind: str, title: str, content: str, topic: str = "",
        related_paths: list[str] | None = None, entry_id: str = "", revision: str = "",
        supersedes: str = "", keep_reference: bool = False,
        session_id: str = "", task_id: str = "", agent: str = "",
    ) -> ReportResult:
        """Save durable context, spec, scenario, adr, architecture, glossary or runbook. Omit Git logs and private data.
        Path-only context returns skipped unless keep_reference=true.
        Edit by entry_id and revision, or reuse a full hit with agent, session_id and active task_id.
        Use supersedes for a new ADR."""
        root = knowledge_root(project_root, writing=True)
        guard = nullcontext()
        if entry_id and not forest_knowledge.ID.fullmatch(entry_id):
            raise ToolError("knowledge_invalid: 无效的知识 ID")
        if isinstance(revision, str):
            revision = revision.strip()
        if entry_id and not revision:
            history, claim = history_scope(root, session_id, task_id)
            seen = history.full_revision(entry_id) if history else None
            if not seen or not agent.strip():
                hint = "请用 knowledge.read(entry_id=…) 读取全文并传入 revision。"
                missing = [
                    name for name, value in (
                        ("agent", agent), ("session_id", session_id), ("task_id", task_id),
                    ) if not value.strip()
                ]
                if missing:
                    names = "、".join(missing[:-1]) + (" 和 " if len(missing) > 1 else "") + missing[-1]
                    hint = f"使用认领快照需提供非空 {names}；或" + hint
                raise ToolError("revision_required: " + hint)
            revision = seen
            guard = coordinator.claimed_edit(str(root), task_id, session_id, agent, entry_id, revision, claim)

        @contextmanager
        def guarded_write():
            with guard:
                # Recheck after waiting for the knowledge lock and validating the lease.
                check_mirror(root, remember=True, initialize=True)
                yield

        try:
            row = forest_knowledge.upsert(
                root, knowledge_lock(root), kind, title, content, topic=topic, related_paths=related_paths,
                entry_id=entry_id, revision=revision, supersedes=supersedes, keep_reference=keep_reference,
                write_guard=guarded_write(),
            )
            if "skipped" in row:
                return {"report": row}
            return {"report": {name: row[name] for name in ("id", "revision", "line", "path")}}
        except LeaseLost as exc:
            raise ToolError(str(exc)) from exc
        except (ValueError, OSError) as exc:
            raise ToolError(f"knowledge_invalid: {exc}") from exc
        except sqlite3.Error as exc:
            raise ToolError(f"state_busy: 状态库暂时不可用，请稍后重试。{exc}") from exc

    @server.tool(name="forest.validate", annotations=READ_ONLY, structured_output=True)
    def validate(project_root: str, paths: list[str] | None = None) -> ReportResult:
        """Validate the document forest, optionally limited to given paths."""
        with forest_config_errors():
            root = project_path(project_root)
            report = check_forest(root, paths or [])
            observe_mirror(root)
            return {"report": report}

    return server
