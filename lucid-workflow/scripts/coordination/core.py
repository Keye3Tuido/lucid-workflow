"""Transactional coordination core for the optional MCP service."""

from __future__ import annotations

import json
import re
import sqlite3
import time
import uuid
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterator


class CoordinationError(ValueError):
    pass


class LeaseLost(CoordinationError):
    pass


PAGE_SIZE = 50
EVENT_LIMIT = 1000
LEASE_SECONDS = 300
LEASE_LOST_MESSAGE = (
    "lease_lost: 当前执行者或会话没有有效租约。请用原 agent 和 session_id 调用 tasks.claim，"
    "认领成功后重试。任务被其他会话认领时，请先核对任务状态。"
)
UNKNOWN_KNOWLEDGE_BASELINE = json.dumps({"entries": {}, "paths": {}, "unknown": True})


def page_limit(limit: int) -> int:
    if not 1 <= limit <= 100:
        raise CoordinationError("limit must be between 1 and 100")
    return limit


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


class Coordinator:
    def __init__(
        self,
        database: Path,
        lease_seconds: float = LEASE_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.database = database
        self.lease_seconds = lease_seconds
        self.clock = clock
        database.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as connection:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS tasks (
                    project TEXT NOT NULL,
                    id TEXT NOT NULL,
                    title TEXT NOT NULL,
                    status TEXT NOT NULL,
                    executor TEXT,
                    session_id TEXT,
                    claim_id TEXT,
                    knowledge_state TEXT,
                    lease_until REAL,
                    verification TEXT,
                    acceptance_evidence TEXT,
                    acceptance_criteria TEXT NOT NULL,
                    write_scope TEXT NOT NULL DEFAULT '',
                    blocked_reason TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    started_at TEXT,
                    completed_at TEXT,
                    accepted_at TEXT,
                    PRIMARY KEY (project, id)
                );
                CREATE TABLE IF NOT EXISTS dependencies (
                    project TEXT NOT NULL,
                    task_id TEXT NOT NULL,
                    dependency_id TEXT NOT NULL,
                    PRIMARY KEY (project, task_id, dependency_id)
                );
                CREATE TABLE IF NOT EXISTS questions (
                    project TEXT NOT NULL,
                    id TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    scope TEXT NOT NULL,
                    question TEXT NOT NULL,
                    status TEXT NOT NULL,
                    answer TEXT,
                    metadata TEXT NOT NULL DEFAULT '{}',
                    PRIMARY KEY (project, id)
                );
                CREATE TABLE IF NOT EXISTS events (
                    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                    project TEXT NOT NULL,
                    agent TEXT,
                    action TEXT NOT NULL,
                    task_id TEXT,
                    detail TEXT
                );
                CREATE TABLE IF NOT EXISTS counters (
                    project TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    next_number INTEGER NOT NULL,
                    PRIMARY KEY (project, kind)
                );
                CREATE TABLE IF NOT EXISTS project_aliases (
                    alias TEXT PRIMARY KEY,
                    project TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS relocated_ids (
                    alias TEXT NOT NULL,
                    old_id TEXT NOT NULL,
                    new_id TEXT NOT NULL,
                    PRIMARY KEY (alias, old_id)
                );
                CREATE TABLE IF NOT EXISTS requirement_sessions (
                    session_key TEXT PRIMARY KEY,
                    project TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS review_commits (
                    session_key TEXT PRIMARY KEY,
                    operation_id TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS requirement_sessions_project ON requirement_sessions(project);
                CREATE INDEX IF NOT EXISTS events_project_sequence ON events(project, sequence);
                """
            )
        connection.close()
        with self._write() as connection:
            columns = {row["name"] for row in connection.execute("PRAGMA table_info(questions)")}
            if "metadata" not in columns:
                connection.execute("ALTER TABLE questions ADD COLUMN metadata TEXT NOT NULL DEFAULT '{}'")
            task_columns = {row["name"] for row in connection.execute("PRAGMA table_info(tasks)")}
            if "knowledge_state" not in task_columns:
                connection.execute("ALTER TABLE tasks ADD COLUMN knowledge_state TEXT")
            if "claim_id" not in task_columns:
                connection.execute("ALTER TABLE tasks ADD COLUMN claim_id TEXT")

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.database, timeout=5, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout=5000")
        return connection

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            yield connection
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()

    def _read(self, sql: str, parameters: tuple = ()) -> list[dict]:
        connection = self._connect()
        try:
            return [dict(row) for row in connection.execute(sql, parameters).fetchall()]
        finally:
            connection.close()

    def requirement_session_keys(self, project: str | None = None) -> set[str]:
        if project is None:
            rows = self._read("SELECT session_key FROM requirement_sessions")
        else:
            rows = self._read("SELECT session_key FROM requirement_sessions WHERE project = ?", (project,))
        return {row["session_key"] for row in rows}

    def requirement_session_project(self, session_key: str) -> str | None:
        rows = self._read("SELECT project FROM requirement_sessions WHERE session_key = ?", (session_key,))
        return rows[0]["project"] if rows else None

    def register_requirement_session(self, session_key: str, project: str) -> None:
        if self.requirement_session_project(session_key) == project:
            return
        with self._write() as connection:
            connection.execute(
                "INSERT OR IGNORE INTO requirement_sessions (session_key, project) VALUES (?, ?)",
                (session_key, project),
            )
            owner = connection.execute(
                "SELECT project FROM requirement_sessions WHERE session_key = ?", (session_key,),
            ).fetchone()
            if owner["project"] != project:
                raise CoordinationError("要求会话已登记到其他项目")

    @staticmethod
    def _project(connection: sqlite3.Connection, project: str, *ids: str) -> str:
        alias = connection.execute("SELECT project FROM project_aliases WHERE alias = ?", (project,)).fetchone()
        if alias:
            for item_id in ids:
                moved = connection.execute(
                    "SELECT new_id FROM relocated_ids WHERE alias = ? AND old_id = ?", (project, item_id),
                ).fetchone()
                if moved:
                    raise CoordinationError(f"已迁移的 {project}/{item_id} 请使用 {alias['project']}/{moved['new_id']}")
                prefix, _, number = item_id.partition("-")
                if prefix in {"TASK", "Q"} and number.isdecimal():
                    kind = "tasks" if prefix == "TASK" else "questions"
                    counter = connection.execute(
                        "SELECT next_number FROM counters WHERE project = ? AND kind = ?", (project, kind),
                    ).fetchone()
                    if counter and int(number) < counter["next_number"]:
                        raise CoordinationError(f"旧编号 {project}/{item_id} 已归档，请使用项目根目录和当前编号")
            return alias["project"]
        if not Path(project).is_absolute():
            return project
        root = str(Path(project).resolve())
        # v1.4.2 allocated IDs under the exact key. Keep that queue until explicit binding.
        if root != project and connection.execute(
            "SELECT 1 FROM counters WHERE project = ? LIMIT 1", (project,),
        ).fetchone():
            return project
        return root

    def project_key(self, project: str) -> str:
        connection = self._connect()
        try:
            return self._project(connection, project)
        finally:
            connection.close()

    def matches_bootstrap_root(self, project: str, root: Path, *, readonly: bool) -> bool:
        """Allow a fresh directory basename only as a read hint, never as a binding."""
        with closing(self._connect()) as connection:
            key = self._project(connection, project)
            if key == str(root):
                return True
            if not readonly or project != root.name or key != project:
                return False
            # Counters survive cleanup of tasks and questions in legacy queues.
            return connection.execute(
                "SELECT 1 FROM counters WHERE project = ? LIMIT 1", (project,),
            ).fetchone() is None

    def _legacy_project_keys(self, connection: sqlite3.Connection, project: str) -> list[str]:
        """Bound aliases, raw project keys and legacy paths that belong to the primary key."""
        primary = self._project(connection, project)
        keys = []
        frontier = [primary]
        while frontier:
            rows = connection.execute(
                f"SELECT alias FROM project_aliases WHERE project IN ({self._in_clause(frontier)})",
                tuple(frontier),
            ).fetchall()
            added = [row["alias"] for row in rows if row["alias"] != primary and row["alias"] not in keys]
            keys.extend(added)
            frontier = added
        if not Path(primary).is_absolute():
            return keys
        root = str(Path(primary).resolve())
        rows = connection.execute("SELECT project FROM counters UNION SELECT project FROM tasks").fetchall()
        for row in rows:
            value = row[0]
            if value == primary or value in keys or not Path(value).is_absolute():
                continue
            try:
                if str(Path(value).resolve()) == root:
                    keys.append(value)
            except OSError:
                continue
        return keys

    def _task_lineage(self, connection: sqlite3.Connection, project: str, task_id: str) -> list[tuple[str, str]]:
        """Project keys and IDs that may hold the task or its events across bind_project relocations."""
        primary = self._project(connection, project)
        has_primary = bool(connection.execute(
            "SELECT 1 FROM tasks WHERE project=? AND id=?", (primary, task_id)).fetchone())
        all_keys = [primary, *self._legacy_project_keys(connection, primary)]
        aliases = {row["alias"]: row["project"] for row in connection.execute(
            "SELECT alias, project FROM project_aliases").fetchall()}
        rows = connection.execute(
            f"SELECT alias, old_id, new_id FROM relocated_ids WHERE alias IN ({self._in_clause(all_keys)})",
            tuple(all_keys),
        ).fetchall()
        edges = [(row["alias"], row["old_id"], aliases.get(row["alias"], row["alias"]), row["new_id"])
                 for row in rows]
        new_edges = [(alias, old_id) for alias, old_id, _, new_id in edges if new_id == task_id]
        old_edges = [(alias, old_id) for alias, old_id, _, new_id in edges if old_id == task_id]
        if has_primary:
            if not new_edges:
                return [(primary, task_id)]
            seed = new_edges
        else:
            keys = self._task_projects(connection, project, task_id)
            if new_edges:
                seed = new_edges
            elif len(old_edges) > 1:
                # An old ID reused by several aliases: the reference is unresolved.
                return [(key, task_id) for key in keys]
            elif old_edges:
                seed = old_edges
            else:
                # The task may have been cleaned before its alias was bound; its events stay under alias keys.
                return [(key, task_id) for key in dict.fromkeys([*keys, *all_keys])]
        lineage = set(seed)
        frontier = list(seed)
        while frontier:
            node = frontier.pop()
            for alias, old_id, target, new_id in edges:
                left, right = (alias, old_id), (target, new_id)
                if node == left and right not in lineage:
                    lineage.add(right)
                    frontier.append(right)
                elif node == right and left not in lineage:
                    lineage.add(left)
                    frontier.append(left)
        if any(pair not in lineage for pair in old_edges):
            # Another alias reused this ID as an old ID outside the chain; refuse to guess.
            return [(primary, task_id)]
        return sorted(lineage)

    def _task_projects(self, connection: sqlite3.Connection, project: str, task_id: str) -> list[str]:
        """Find the queue holding task_id; legacy raw keys are used only if the primary queue lacks the ID."""
        primary = self._project(connection, project)
        if connection.execute("SELECT 1 FROM tasks WHERE project=? AND id=?", (primary, task_id)).fetchone():
            return [primary]
        legacy = [key for key in self._legacy_project_keys(connection, primary)
                  if connection.execute("SELECT 1 FROM tasks WHERE project=? AND id=?", (key, task_id)).fetchone()]
        return legacy or [primary]

    @staticmethod
    def _in_clause(keys: list[str]) -> str:
        return ",".join("?" for _ in keys)

    def task_reference(self, root: str, reference: str) -> tuple[str, dict[str, str]]:
        """Resolve a qualified reference, or report the possible meanings of a legacy ID."""
        namespace, separator, task_id = reference.rpartition("::")
        if not separator:
            task_id = reference
        elif not re.fullmatch(r"TASK-[0-9]{3,}", task_id):
            raise CoordinationError(f"无效的任务引用：{reference}")
        elif namespace == root:
            return task_id, {}
        with closing(self._connect()) as connection:
            aliases = connection.execute(
                """SELECT a.alias, r.new_id FROM project_aliases AS a
                   LEFT JOIN relocated_ids AS r ON r.alias = a.alias AND r.old_id = ?
                   WHERE a.project = ?""", (task_id, root),
            ).fetchall()
            moved = {row["alias"]: row["new_id"] for row in aliases if row["new_id"]}
            if separator:
                if namespace in moved:
                    return moved[namespace], {}
                if Path(namespace).is_absolute() and self._project(connection, namespace, task_id) == root:
                    return task_id, {}
                raise CoordinationError(f"无法解析带项目标识的任务引用：{reference}")
            if moved:
                canonical = connection.execute(
                    "SELECT 1 FROM tasks WHERE project = ? AND id = ?", (root, task_id),
                ).fetchone()
                if canonical:
                    moved[root] = task_id
            return task_id, moved

    def bind_project(self, root: str, aliases: list[str]) -> dict[str, dict[str, str]]:
        """Unify explicitly identified aliases without reusing ambiguous legacy IDs."""
        root = str(Path(root).resolve())
        relocations = {}
        with self._write() as connection:
            for alias in dict.fromkeys(aliases):
                if alias == root:
                    continue
                if not alias.strip() or (Path(alias).is_absolute() and str(Path(alias).resolve()) != root):
                    raise CoordinationError("项目别名必须指向同一项目根目录")
                existing = connection.execute(
                    "SELECT project FROM project_aliases WHERE alias = ?", (alias,),
                ).fetchone()
                if existing:
                    if existing["project"] != root:
                        raise CoordinationError(f"别名 {alias} 已绑定其他项目")
                else:
                    self._merge_alias(connection, alias, root)
                relocations[alias] = {
                    row["old_id"]: row["new_id"] for row in connection.execute(
                        "SELECT old_id, new_id FROM relocated_ids WHERE alias = ?", (alias,),
                    )
                }
        return relocations

    def _merge_alias(self, connection: sqlite3.Connection, alias: str, root: str) -> None:
        live = connection.execute(
            "SELECT 1 FROM tasks WHERE project = ? AND status = 'working' AND lease_until > ?",
            (alias, self.clock()),
        ).fetchone()
        if live:
            raise CoordinationError(f"别名 {alias} 仍有有效认领，请完成或释放后再绑定")
        mapped = {}
        for table, prefix in (("tasks", "TASK"), ("questions", "Q")):
            ids = [row["id"] for row in connection.execute(
                f"SELECT id FROM {table} WHERE project = ? ORDER BY length(id), id", (alias,),
            )]
            next_number = connection.execute(
                "SELECT MAX(next_number) FROM counters WHERE kind = ? AND project IN (?, ?)",
                (table, alias, root),
            ).fetchone()[0] or 1
            # Reserve the old number ranges even when their completed tasks have been cleaned.
            connection.execute(
                "INSERT OR REPLACE INTO counters(project, kind, next_number) VALUES (?, ?, ?)",
                (root, table, next_number),
            )
            for original in ids:
                new_id = self._next_number(connection, root, table, prefix)
                connection.execute(
                    f"UPDATE {table} SET project = ?, id = ? WHERE project = ? AND id = ?",
                    (root, new_id, alias, original),
                )
                connection.execute("INSERT INTO relocated_ids VALUES (?, ?, ?)", (alias, original, new_id))
                if table == "tasks":
                    mapped[original] = new_id
        for row in connection.execute("SELECT * FROM dependencies WHERE project = ?", (alias,)).fetchall():
            connection.execute("INSERT INTO dependencies VALUES (?, ?, ?)", (
                root, mapped[row["task_id"]], mapped[row["dependency_id"]],
            ))
        connection.execute("DELETE FROM dependencies WHERE project = ?", (alias,))
        connection.execute("INSERT INTO project_aliases VALUES (?, ?)", (alias, root))

    @staticmethod
    def _event(
        connection: sqlite3.Connection,
        project: str,
        action: str,
        agent: str | None = None,
        task_id: str | None = None,
        detail: str | None = None,
    ) -> None:
        connection.execute(
            "INSERT INTO events(project, agent, action, task_id, detail) VALUES (?, ?, ?, ?, ?)",
            (project, agent, action, task_id, detail),
        )
        if action in {"claimed", "heartbeat", "lease_expired"}:
            connection.execute(
                """
                DELETE FROM events WHERE project = ? AND action IN ('claimed', 'heartbeat', 'lease_expired')
                  AND sequence < (SELECT sequence FROM events WHERE project = ?
                    AND action IN ('claimed', 'heartbeat', 'lease_expired') ORDER BY sequence DESC LIMIT 1 OFFSET ?)
                """, (project, project, EVENT_LIMIT - 1),
            )

    @staticmethod
    def _next_number(connection: sqlite3.Connection, project: str, kind: str, prefix: str) -> str:
        connection.execute(
            "INSERT OR IGNORE INTO counters(project, kind, next_number) VALUES (?, ?, 1)",
            (project, kind),
        )
        number = connection.execute(
            "SELECT next_number FROM counters WHERE project = ? AND kind = ?",
            (project, kind),
        ).fetchone()[0]
        connection.execute(
            "UPDATE counters SET next_number = ? WHERE project = ? AND kind = ?",
            (number + 1, project, kind),
        )
        return f"{prefix}-{number:03d}"

    def add_task(
        self,
        project: str,
        title: str,
        acceptance_criteria: list[str],
        dependencies: list[str] | None = None,
        write_scope: str = "",
        *, agent: str | None = None, session_id: str | None = None, knowledge_state: str | None = None,
    ) -> str:
        if agent is not None or session_id is not None:
            if not (agent and agent.strip() and session_id and session_id.strip()):
                raise CoordinationError("claim_arguments: tasks.add 需要同时提供非空 agent 和 session_id")
        elif knowledge_state is not None:
            raise CoordinationError("claim_arguments: 提供 knowledge_state 时需要同时提供 agent 和 session_id")
        if not title.strip():
            raise CoordinationError("title is required")
        if not acceptance_criteria or not all(isinstance(item, str) and item.strip() for item in acceptance_criteria):
            raise CoordinationError("acceptance_criteria must contain non-empty strings")
        now = utc_now()
        with self._write() as connection:
            project = self._project(connection, project, *(dependencies or []))
            task_id = self._next_number(connection, project, "tasks", "TASK")
            for dependency in dict.fromkeys(dependencies or []):
                exists = connection.execute(
                    "SELECT 1 FROM tasks WHERE project = ? AND id = ?",
                    (project, dependency),
                ).fetchone()
                if not exists:
                    raise CoordinationError(f"unknown dependency: {dependency}")
                connection.execute(
                    "INSERT INTO dependencies(project, task_id, dependency_id) VALUES (?, ?, ?)",
                    (project, task_id, dependency),
                )
            connection.execute(
                """
                INSERT INTO tasks(
                    project, id, title, status, write_scope, acceptance_criteria, created_at, updated_at
                ) VALUES (?, ?, ?, 'todo', ?, ?, ?, ?)
                """,
                (
                    project,
                    task_id,
                    title,
                    write_scope,
                    json.dumps(acceptance_criteria, ensure_ascii=False),
                    now,
                    now,
                ),
            )
            self._event(connection, project, "task_added", task_id=task_id)
            if agent and session_id:
                claim = self._claim(connection, project, agent, session_id, task_id, knowledge_state)
                if claim["reason"]:
                    raise CoordinationError(f"{claim['reason']}: tasks.add 已回滚。仅登记待办时省略 agent 和 session_id。")
            return task_id

    def claim_next(self, project: str, agent: str, session_id: str) -> str | None:
        return self.claim_result(project, agent, session_id)["task_id"]

    def claim(self, project: str, task_id: str, agent: str, session_id: str) -> str | None:
        return self.claim_result(project, agent, session_id, task_id=task_id)["task_id"]

    def claim_result(
        self, project: str, agent: str, session_id: str, *, task_id: str | None = None,
        knowledge_state: str | None = None, defer_snapshot: bool = False,
    ) -> dict[str, str | None] | None:
        """Return None only when an eligible task or an active task without a baseline needs a snapshot."""
        if not session_id.strip():
            raise CoordinationError("session_id is required")
        with self._write() as connection:
            project = self._project(connection, project, *([task_id] if task_id else []))
            return self._claim(connection, project, agent, session_id, task_id, knowledge_state, defer_snapshot)

    def _claim(
        self, connection: sqlite3.Connection, project: str, agent: str, session_id: str,
        task_id: str | None, knowledge_state: str | None, defer_snapshot: bool = False,
    ) -> dict[str, str | None] | None:
        now = self.clock()
        active = connection.execute(
            """
            SELECT id, claim_id, knowledge_state FROM tasks
            WHERE project = ? AND executor = ? AND session_id = ? AND status = 'working' AND lease_until > ?
            """,
            (project, agent, session_id, now),
        ).fetchone()
        if active:
            if task_id is not None and active["id"] != task_id:
                return {"task_id": None, "reason": "executor_busy"}
            missing_claim = active["claim_id"] is None
            missing_baseline = active["knowledge_state"] is None
            if missing_baseline and knowledge_state is None and defer_snapshot:
                # Claims made before baselines existed get one from the caller's scan.
                return None
            if missing_claim or (missing_baseline and knowledge_state is not None):
                connection.execute(
                    """UPDATE tasks SET claim_id = COALESCE(claim_id, ?),
                       knowledge_state = COALESCE(knowledge_state, ?)
                       WHERE project = ? AND id = ?""",
                    (uuid.uuid4().hex, knowledge_state, project, active["id"]),
                )
            return {"task_id": active["id"], "reason": None}
        expired = connection.execute(
            """
            SELECT id, executor FROM tasks
            WHERE project = ? AND status = 'working' AND lease_until <= ?
              AND (? IS NULL OR id = ?)
            """,
            (project, now, task_id, task_id),
        ).fetchall()
        for task in expired:
            connection.execute(
                """
                UPDATE tasks SET status = 'todo', executor = NULL, session_id = NULL, claim_id = NULL,
                    lease_until = NULL, started_at = NULL, knowledge_state = NULL, updated_at = ?
                WHERE project = ? AND id = ?
                """,
                (utc_now(), project, task["id"]),
            )
            self._event(
                connection,
                project,
                "lease_expired",
                agent=task["executor"],
                task_id=task["id"],
            )
        candidate = connection.execute(
            """
            SELECT T.id FROM tasks AS T
            WHERE T.project = ? AND T.status = 'todo' AND T.blocked_reason IS NULL
              AND (? IS NULL OR T.id = ?)
              AND NOT EXISTS (
                  SELECT 1 FROM dependencies AS D
                  JOIN tasks AS P ON P.project = D.project AND P.id = D.dependency_id
                  WHERE D.project = T.project AND D.task_id = T.id
                    AND P.status NOT IN ('done', 'accepted')
              )
              AND (
                  T.write_scope = '' OR NOT EXISTS (
                      SELECT 1 FROM tasks AS W
                      WHERE W.project = T.project AND W.status = 'working'
                        AND W.lease_until > ? AND W.write_scope = T.write_scope
                  )
              )
            ORDER BY length(T.id), T.id LIMIT 1
            """,
            (project, task_id, task_id, now),
        ).fetchone()
        if not candidate:
            return {"task_id": None, "reason": self._claim_failure(connection, project, task_id, now)}
        if defer_snapshot:
            return None
        task_id = candidate["id"]
        now_text = utc_now()
        connection.execute(
            """
            UPDATE tasks SET status = 'working', executor = ?, session_id = ?, lease_until = ?, claim_id = ?,
                started_at = ?, updated_at = ?, knowledge_state = ?
            WHERE project = ? AND id = ? AND status = 'todo'
            """,
            (agent, session_id, now + self.lease_seconds, uuid.uuid4().hex, now_text, now_text,
             knowledge_state, project, task_id),
        )
        self._event(connection, project, "claimed", agent=agent, task_id=task_id)
        return {"task_id": task_id, "reason": None}

    @staticmethod
    def _claim_failure(connection: sqlite3.Connection, project: str, task_id: str | None, now: float) -> str:
        if task_id is None:
            return "no_eligible_tasks"
        task = connection.execute("SELECT * FROM tasks WHERE project = ? AND id = ?", (project, task_id)).fetchone()
        if task is None:
            return "not_found"
        if task["status"] != "todo":
            return {"working": "already_claimed", "done": "already_done", "accepted": "already_accepted"}[task["status"]]
        if task["blocked_reason"]:
            return "blocked"
        dependency = connection.execute(
            """SELECT 1 FROM dependencies AS D JOIN tasks AS P ON P.project = D.project AND P.id = D.dependency_id
               WHERE D.project = ? AND D.task_id = ? AND P.status NOT IN ('done', 'accepted')""",
            (project, task_id),
        ).fetchone()
        return "dependency_pending" if dependency else "write_scope_busy"

    def heartbeat(self, project: str, agent: str, task_id: str, session_id: str) -> None:
        with self._write() as connection:
            project = self._project(connection, project, task_id)
            now = self.clock()
            self._require_lease(connection, project, task_id, agent, session_id, now)
            task = connection.execute(
                "SELECT claim_id, knowledge_state FROM tasks WHERE project = ? AND id = ?",
                (project, task_id),
            ).fetchone()
            updates, parameters = ["lease_until = ?"], [now + self.lease_seconds]
            if task["claim_id"] is None:
                # Repair claims made before claim tokens and knowledge baselines existed.
                updates.append("claim_id = ?")
                parameters.append(uuid.uuid4().hex)
                if task["knowledge_state"] is None:
                    updates.append("knowledge_state = ?")
                    parameters.append(UNKNOWN_KNOWLEDGE_BASELINE)
            connection.execute(
                f"UPDATE tasks SET {', '.join(updates)} WHERE project = ? AND id = ?",
                (*parameters, project, task_id),
            )
            self._event(connection, project, "heartbeat", agent=agent, task_id=task_id)

    @staticmethod
    def _require_lease(connection, project, task_id, agent, session_id, now) -> None:
        task = connection.execute(
            "SELECT status, executor, session_id, lease_until FROM tasks WHERE project = ? AND id = ?",
            (project, task_id),
        ).fetchone()
        if not task or task["status"] != "working" or task["executor"] != agent or task["lease_until"] <= now:
            raise LeaseLost("lease_lost")
        if not session_id or task["session_id"] != session_id:
            raise LeaseLost("lease belongs to a different session")

    def release(self, project: str, agent: str, task_id: str, session_id: str, reason: str,
                *, claim: str | None = None) -> None:
        if not reason.strip():
            raise CoordinationError("release reason is required")
        with self._write() as connection:
            project = self._project(connection, project, task_id)
            self._require_lease(connection, project, task_id, agent, session_id, self.clock())
            if claim is not None:
                current = connection.execute(
                    "SELECT claim_id FROM tasks WHERE project = ? AND id = ?",
                    (project, task_id),
                ).fetchone()
                if current["claim_id"] != claim:
                    raise LeaseLost(LEASE_LOST_MESSAGE)
            connection.execute(
                """UPDATE tasks SET status = 'todo', executor = NULL, session_id = NULL, claim_id = NULL,
                   lease_until = NULL, started_at = NULL, knowledge_state = NULL, blocked_reason = ?, updated_at = ?
                   WHERE project = ? AND id = ?""",
                (reason, utc_now(), project, task_id),
            )
            self._event(connection, project, "released", agent=agent, task_id=task_id)

    def claim_token(self, project: str, task_id: str, session_id: str) -> str | None:
        """Token of the claim currently recorded on task_id for session_id, including expired leases."""
        with closing(self._connect()) as connection:
            keys = self._task_projects(connection, project, task_id)
            row = connection.execute(
                f"""SELECT claim_id FROM tasks WHERE project IN ({self._in_clause(keys)})
                    AND id=? AND session_id=? AND status='working'""",
                (*keys, task_id, session_id),
            ).fetchone()
        return row["claim_id"] if row else None

    @contextmanager
    def claimed_edit(
        self, project: str, task_id: str, session_id: str, agent: str, entry_id: str, revision: str,
        claim: str | None,
    ):
        """Fence lease transfers and claim changes during guarded writes and early no-op returns.

        Runs after taking the file lock; the caller must hold it around the guarded work."""
        if any(char in entry_id for char in '"\\\x00'):
            raise CoordinationError("无效的知识 ID")
        with self._write() as connection:
            keys = self._task_projects(connection, project, task_id)
            path = f'$.entries."{entry_id}"'
            lease = f"""WHERE project IN ({self._in_clause(keys)}) AND id=? AND session_id=?
                        AND status='working' AND executor=? AND lease_until>? AND claim_id IS ?"""
            lease_args = (*keys, task_id, session_id, agent, self.clock(), claim)
            active = connection.execute(
                f"SELECT json_valid(knowledge_state) AS valid FROM tasks {lease}", lease_args,
            ).fetchone()
            # NULL state means the task has no baseline; malformed or non-object JSON is corrupt.
            if active and active["valid"] == 0:
                raise LeaseLost("state_invalid: 任务知识复核状态损坏，请检查任务记录。")
            if active and active["valid"] == 1:
                shape = connection.execute(
                    f"""SELECT json_type(knowledge_state) AS kind,
                               json_type(knowledge_state, '$.entries') AS entries,
                               json_type(knowledge_state, '$.paths') AS paths,
                               json_type(knowledge_state, ?) AS entry,
                               json_array_length(knowledge_state, ?) AS length,
                               json_type(knowledge_state, ?) AS revision,
                               json_type(knowledge_state, ?) AS title,
                               json_type(knowledge_state, ?) AS links,
                               EXISTS (SELECT 1 FROM json_each(knowledge_state, ?) WHERE type <> 'text') AS bad_links
                        FROM tasks {lease}""",
                    (path, path, f"{path}[0]", f"{path}[1]", f"{path}[2]", f"{path}[2]", *lease_args),
                ).fetchone()
                if shape and (shape["kind"] != "object" or shape["entries"] != "object"
                              or shape["paths"] != "object"):
                    raise LeaseLost("state_invalid: 任务知识复核状态损坏，请检查任务记录。")
                if shape and shape["entry"] is not None and (
                        shape["entry"] != "array" or shape["length"] != 3
                        or shape["revision"] != "text" or shape["title"] != "text"
                        or shape["links"] != "array" or shape["bad_links"]):
                    raise LeaseLost("state_invalid: 任务知识复核状态损坏，请检查任务记录。")
            task = connection.execute(
                f"""SELECT json_extract(knowledge_state, ?) AS baseline,
                           json_type(knowledge_state, ?) AS known,
                           json_extract(knowledge_state, '$.unknown') AS unknown
                    FROM tasks WHERE project IN ({self._in_clause(keys)}) AND id=? AND session_id=?
                    AND status='working' AND executor=? AND lease_until>? AND claim_id IS ?""",
                (f"{path}[0]", path, *keys, task_id, session_id, agent, self.clock(), claim),
            ).fetchone()
            if not task:
                current = connection.execute(
                    f"""SELECT 1 FROM tasks WHERE project IN ({self._in_clause(keys)}) AND id=? AND session_id=?
                        AND status='working' AND executor=? AND lease_until>?""",
                    (*keys, task_id, session_id, agent, self.clock()),
                ).fetchone()
                if current:
                    raise LeaseLost(
                        "revision_required: 认领已变化或读取不在当前认领期间，"
                        "请用 knowledge.read(entry_id=…) 读取全文并传入 revision。"
                    )
                finished = connection.execute(
                    f"""SELECT 1 FROM tasks WHERE project IN ({self._in_clause(keys)}) AND id=?
                        AND status IN ('done', 'accepted')""",
                    (*keys, task_id),
                ).fetchone()
                if finished or self._cleaned_task(connection, project, task_id):
                    raise LeaseLost("revision_required: 请用 knowledge.read(entry_id=…) 读取全文并传入 revision。")
                raise LeaseLost(LEASE_LOST_MESSAGE)
            # Entries created after the claim have no baseline revision; upsert checks the file revision.
            if task["known"] is not None and not task["unknown"] and task["baseline"] != revision:
                raise LeaseLost("revision_required: 请用 knowledge.read(entry_id=…) 读取全文并传入 revision。")
            yield

    def knowledge_baseline(self, project: str, task_id: str, session_id: str, agent: str) -> dict | None:
        with closing(self._connect()) as connection:
            keys = self._task_projects(connection, project, task_id)
            rows = connection.execute(
                f"""SELECT title, acceptance_criteria, knowledge_state, claim_id FROM tasks
                    WHERE project IN ({self._in_clause(keys)}) AND id=? AND session_id=?
                    AND executor=? AND status='working'""",
                (*keys, task_id, session_id, agent),
            ).fetchall()
        return dict(rows[0]) if rows else None

    def resolved_task_exists(self, project: str, task_id: str, session_id: str, selected: list[str]) -> bool:
        """True for an in-scope task whose knowledge review was resolved (or cleaned after resolution)."""
        with closing(self._connect()) as connection:
            lineage = self._task_lineage(connection, project, task_id)
            reviewed = any(connection.execute(
                "SELECT 1 FROM events WHERE project=? AND action='knowledge_reviewed' AND task_id=?",
                pair,
            ).fetchone() for pair in lineage)
            if not reviewed:
                return False
            ids = ",".join("?" for _ in selected)
            for key, item in lineage:
                row = connection.execute(
                    f"""SELECT 1 FROM tasks WHERE project=? AND id=?
                        AND status IN ('done', 'accepted') AND knowledge_state IS NULL
                        AND (session_id=? OR id IN ({ids}))""",
                    (key, item, session_id, *selected),
                ).fetchone()
                if row:
                    return True
            return self._cleaned_task(connection, project, task_id)

    def _cleaned_task(self, connection: sqlite3.Connection, project: str, task_id: str) -> bool:
        for key, item in self._task_lineage(connection, project, task_id):
            for row in connection.execute(
                """SELECT detail FROM events WHERE project=? AND action='accepted_cleaned'
                   AND detail IS NOT NULL""",
                (key,),
            ).fetchall():
                if item in str(row["detail"]).split(","):
                    return True
        return False

    def store_deferred_knowledge(self, project: str, task_id: str, updated: str, session_id: str = "") -> None:
        with self._write() as connection:
            keys = self._task_projects(connection, project, task_id)
            if len(keys) > 1:
                rows = connection.execute(
                    f"""SELECT project, session_id FROM tasks WHERE project IN ({self._in_clause(keys)})
                        AND id=? AND status='done' AND json_extract(knowledge_state, '$.deferred') IS NOT NULL""",
                    (*keys, task_id),
                ).fetchall()
                if len(rows) > 1 and session_id:
                    matched = [row for row in rows if row["session_id"] == session_id]
                    if len(matched) == 1:
                        rows = matched
                if len(rows) == 1:
                    keys = [rows[0]["project"]]
                elif rows:
                    raise CoordinationError(
                        f"task_id_ambiguous: 编号 {task_id} 同时存在于多个旧队列，"
                        "请用 workflow.bind_project 绑定后重试"
                    )
            connection.execute(
                f"""UPDATE tasks SET knowledge_state=? WHERE project IN ({self._in_clause(keys)}) AND id=?
                    AND status='done' AND json_extract(knowledge_state, '$.deferred') IS NOT NULL""",
                (updated, *keys, task_id),
            )

    def pending_knowledge(self, project: str, session_id: str, task_ids: list[str]) -> dict[str, dict]:
        return self.pending_reviews(project, session_id, task_ids)[0]

    def pending_reviews(self, project: str, session_id: str, task_ids: list[str]):
        """Fetch completion evidence from the same rows as the pending checks."""
        evidence = {}
        with closing(self._connect()) as connection:
            primary = self._project(connection, project)
            ids = ",".join("?" for _ in task_ids)
            rows = connection.execute(
                f"""SELECT id, knowledge_state, verification FROM tasks WHERE project=?
                    AND status='done' AND knowledge_state IS NOT NULL
                    AND (session_id=? OR id IN ({ids}))
                    ORDER BY length(id), id""",
                (primary, session_id, *task_ids),
            ).fetchall()
            found = {}
            for row in rows:
                found[row["id"]] = self._parse_knowledge_state(row)
                evidence[row["id"]] = row["verification"] or ""
            for key in self._legacy_project_keys(connection, primary):
                legacy = connection.execute(
                    f"""SELECT T.id, T.knowledge_state, T.verification FROM tasks AS T WHERE T.project=?
                        AND T.status='done' AND T.knowledge_state IS NOT NULL
                        AND (T.session_id=? OR T.id IN ({ids}))
                        AND NOT EXISTS (SELECT 1 FROM tasks AS P WHERE P.project=? AND P.id=T.id)
                        ORDER BY length(T.id), T.id""",
                    (key, session_id, *task_ids, primary),
                ).fetchall()
                for row in legacy:
                    if row["id"] in found:
                        raise CoordinationError(
                            f"task_id_ambiguous: 编号 {row['id']} 同时存在于多个旧队列，"
                            "请用 workflow.bind_project 绑定后重试"
                        )
                    found[row["id"]] = self._parse_knowledge_state(row)
                    evidence[row["id"]] = row["verification"] or ""
        return found, evidence

    @staticmethod
    def _parse_knowledge_state(row: sqlite3.Row) -> dict:
        try:
            value = json.loads(row["knowledge_state"])
        except (ValueError, TypeError) as exc:
            raise CoordinationError(f"state_invalid: 任务 {row['id']} 的知识复核状态损坏") from exc
        if not isinstance(value, dict):
            raise CoordinationError(f"state_invalid: 任务 {row['id']} 的知识复核状态损坏")
        return value

    def _resolve_knowledge(self, connection: sqlite3.Connection, project: str, resolutions: dict[str, str],
                           session_id: str = ""):
        for task_id, detail in resolutions.items():
            keys = self._task_projects(connection, project, task_id)
            if len(keys) > 1:
                rows = connection.execute(
                    f"""SELECT project, session_id FROM tasks WHERE project IN ({self._in_clause(keys)})
                        AND id=? AND status='done' AND knowledge_state IS NOT NULL""",
                    (*keys, task_id),
                ).fetchall()
                if len(rows) > 1 and session_id:
                    matched = [row for row in rows if row["session_id"] == session_id]
                    if len(matched) == 1:
                        rows = matched
                if len(rows) == 1:
                    keys = [rows[0]["project"]]
                elif rows:
                    raise CoordinationError(
                        f"task_id_ambiguous: 编号 {task_id} 同时存在于多个旧队列，"
                        "请用 workflow.bind_project 绑定后重试"
                    )
            changed = connection.execute(
                f"""UPDATE tasks SET knowledge_state=NULL WHERE project IN ({self._in_clause(keys)})
                    AND id=? AND status='done' AND knowledge_state IS NOT NULL""",
                (*keys, task_id),
            )
            if changed.rowcount:
                self._event(connection, keys[0], "knowledge_reviewed", task_id=task_id, detail=detail)

    @contextmanager
    def knowledge_review(self, project: str, resolutions: dict[str, str], session_id: str = ""):
        with self._write() as connection:
            self._resolve_knowledge(connection, project, resolutions, session_id)
            yield

    def complete(self, project: str, agent: str, task_id: str, verification: str, session_id: str,
                 *, knowledge_state: str | None = None, claim: str | None = None) -> None:
        if not verification.strip():
            raise CoordinationError("verification is required")
        with self._write() as connection:
            project = self._project(connection, project, task_id)
            self._require_lease(connection, project, task_id, agent, session_id, self.clock())
            current = connection.execute(
                "SELECT knowledge_state, claim_id FROM tasks WHERE project = ? AND id = ?",
                (project, task_id),
            ).fetchone()
            if claim is not None and current["claim_id"] != claim:
                raise LeaseLost(LEASE_LOST_MESSAGE)
            if claim is None and (knowledge_state is not None
                                  or current["knowledge_state"] is not None):
                raise LeaseLost(
                    "lease_lost: 写入知识复核状态需要当前认领标识。请重新用 tasks.claim 认领后再完成。"
                )
            now_text = utc_now()
            connection.execute(
                """
                UPDATE tasks SET status = 'done', lease_until = NULL, verification = ?,
                    completed_at = ?, updated_at = ?, knowledge_state = ?
                WHERE project = ? AND id = ?
                """,
                (verification, now_text, now_text, knowledge_state, project, task_id),
            )
            self._event(connection, project, "done", agent=agent, task_id=task_id)

    def set_blocked(self, project: str, task_id: str, reason: str | None) -> None:
        with self._write() as connection:
            project = self._project(connection, project, task_id)
            task = connection.execute(
                "SELECT status FROM tasks WHERE project = ? AND id = ?",
                (project, task_id),
            ).fetchone()
            if not task:
                raise CoordinationError("task not found in project")
            if reason is not None and not reason.strip():
                raise CoordinationError("blocked reason must be non-empty")
            if reason is not None and task["status"] not in ("todo", "working"):
                raise CoordinationError("only todo or working tasks can be blocked")
            connection.execute(
                "UPDATE tasks SET blocked_reason = ?, updated_at = ? WHERE project = ? AND id = ?",
                (reason, utc_now(), project, task_id),
            )
            self._event(
                connection,
                project,
                "blocked" if reason is not None else "block_cleared",
                task_id=task_id,
            )

    def review_committed(self, key: str, operation_id: str) -> bool:
        return bool(self._read("SELECT 1 FROM review_commits WHERE session_key=? AND operation_id=?",
                               (key, operation_id)))

    def accept(
        self, project: str, task_ids: list[str], evidence: str, *, cleanup: bool = False,
    ) -> list[str]:
        with self.acceptance(project, task_ids, evidence, cleanup=cleanup) as removed:
            return removed

    @contextmanager
    def acceptance(
        self, project: str, task_ids: list[str], evidence: str, *, cleanup: bool = False,
        blocked: set[str] | None = None,
        receipt: tuple[str, str] | None = None,
        resolutions: dict[str, str] | None = None,
        session_id: str = "",
    ) -> Iterator[list[str]]:
        """Keep task changes uncommitted until the caller persists the validated review."""
        if not evidence.strip() or not task_ids:
            raise CoordinationError("explicit evidence and task scope are required")
        with self._write() as connection:
            project = self._project(connection, project, *task_ids)
            self._resolve_knowledge(connection, project, resolutions or {}, session_id)
            invalid = []
            pending_review = []
            seen = set()
            for task_id in task_ids:
                task = connection.execute(
                    "SELECT status, knowledge_state FROM tasks WHERE project = ? AND id = ?",
                    (project, task_id),
                ).fetchone()
                if not task or task["status"] != "done" or task_id in seen:
                    invalid.append(task_id)
                elif task["knowledge_state"] is not None:
                    pending_review.append(task_id)
                seen.add(task_id)
            problems = []
            if invalid:
                problems.append("acceptance_invalid: 仅可验收未重复的 done 任务，请用 tasks.list 核对：" + ", ".join(invalid))
            if pending_review:
                problems.append(
                    "knowledge_review_required: 请先更新条目或在 workflow.checkpoint / tasks.accept 传 knowledge_unchanged 复核 "
                    + ", ".join(pending_review)
                )
            if blocked:
                problems.append(
                    "task_requirements_blocked: 以下任务的关联要求未通过复核或引用有冲突："
                    + ", ".join(sorted(blocked))
                    + "。请在所属会话核对引用和证据，复核通过后批量验收。不要逐项试写或原样重试。"
                )
            if problems:
                raise CoordinationError("\n".join(problems))
            now_text = utc_now()
            for task_id in task_ids:
                connection.execute(
                    """
                    UPDATE tasks SET status = 'accepted', acceptance_evidence = ?,
                        accepted_at = ?, updated_at = ?
                    WHERE project = ? AND id = ?
                    """,
                    (evidence, now_text, now_text, project, task_id),
                )
                self._event(connection, project, "accepted", task_id=task_id)
            if receipt:
                connection.execute("INSERT OR REPLACE INTO review_commits VALUES (?, ?)", receipt)
            yield self._clean_accepted(connection, project) if cleanup else []

    def clean_accepted(self, project: str) -> list[str]:
        with self._write() as connection:
            return self._clean_accepted(connection, self._project(connection, project))

    def _clean_accepted(self, connection: sqlite3.Connection, project: str) -> list[str]:
        accepted = [
            row["id"]
            for row in connection.execute(
                "SELECT id FROM tasks WHERE project = ? AND status = 'accepted' ORDER BY id",
                (project,),
            ).fetchall()
        ]
        if not accepted:
            return []
        placeholders = ",".join("?" for _ in accepted)
        connection.execute(
            f"""
            DELETE FROM dependencies WHERE project = ?
              AND (task_id IN ({placeholders}) OR dependency_id IN ({placeholders}))
            """,
            (project, *accepted, *accepted),
        )
        connection.execute(
            f"DELETE FROM tasks WHERE project = ? AND id IN ({placeholders})",
            (project, *accepted),
        )
        self._event(connection, project, "accepted_cleaned", detail=",".join(accepted))
        return accepted

    def ask_question(
        self,
        project: str,
        session_id: str,
        question: str,
        scope: str = "session",
        kind: str = "context",
        reason: str = "",
        context: str = "",
        requirement_ids: list[str] | None = None,
    ) -> str:
        if scope not in ("project", "session"):
            raise CoordinationError("invalid question scope")
        if not question.strip():
            raise CoordinationError("question is required")
        if kind not in ("decision", "context"):
            raise CoordinationError("invalid question kind")
        if kind == "decision" and not reason.strip():
            raise CoordinationError("decision question requires a reason")
        if requirement_ids and (
            scope != "session" or any(not re.fullmatch(r"REQ-[0-9]{3,}", item) for item in requirement_ids)
        ):
            raise CoordinationError("requirement IDs must refer to the question's session")
        metadata = json.dumps({
            "kind": kind,
            "reason": reason,
            "context": context,
            "requirement_ids": list(dict.fromkeys(requirement_ids or [])),
        }, ensure_ascii=False)
        with self._write() as connection:
            project = self._project(connection, project)
            existing = connection.execute(
                """
                SELECT id, metadata FROM questions
                WHERE project = ? AND scope = ? AND question = ? AND (scope = 'project' OR session_id = ?)
                ORDER BY id
                """,
                (project, scope, question, session_id),
            )
            for row in existing:
                if json.loads(row["metadata"]).get("kind", "context") == kind:
                    return row["id"]
            question_id = self._next_number(connection, project, "questions", "Q")
            connection.execute(
                """
                INSERT INTO questions(project, id, session_id, scope, question, status, metadata)
                VALUES (?, ?, ?, ?, ?, 'open', ?)
                """,
                (project, question_id, session_id, scope, question, metadata),
            )
            self._event(connection, project, "question_asked", task_id=question_id)
            return question_id

    def answer_question(self, project: str, question_id: str, answer: str, session_id: str | None = None) -> None:
        if not answer.strip():
            raise CoordinationError("answer is required")
        with self._write() as connection:
            if session_id is None:
                moved = connection.execute(
                    "SELECT new_id FROM relocated_ids WHERE alias = ? AND old_id = ?", (project, question_id),
                ).fetchone()
                if moved:
                    question_id = moved["new_id"]
                    project = self._project(connection, project)
                else:
                    project = self._project(connection, project, question_id)
            else:
                project = self._project(connection, project, question_id)
            result = connection.execute(
                """
                UPDATE questions SET status = 'answered', answer = ?
                WHERE project = ? AND id = ? AND status = 'open'
                  AND (session_id = ? OR (? IS NULL AND scope = 'project'))
                """,
                (answer, project, question_id, session_id, session_id),
            )
            if result.rowcount != 1:
                raise CoordinationError("open question not found")
            self._event(connection, project, "question_answered", task_id=question_id)

    def apply_question(self, project: str, session_id: str, question_id: str) -> None:
        with self._write() as connection:
            project = self._project(connection, project, question_id)
            question = connection.execute(
                """
                SELECT status, metadata FROM questions
                WHERE project = ? AND id = ? AND session_id = ?
                """,
                (project, question_id, session_id),
            ).fetchone()
            if question is None or json.loads(question["metadata"]).get("kind") != "decision":
                raise CoordinationError("decision question not found")
            if question["status"] == "applied":
                return
            if question["status"] != "answered":
                raise CoordinationError("decision question must be answered before applying")
            connection.execute(
                "UPDATE questions SET status = 'applied' WHERE project = ? AND id = ?",
                (project, question_id),
            )
            self._event(connection, project, "question_applied", task_id=question_id)

    @staticmethod
    def _unpack_question(question: dict) -> dict:
        metadata = json.loads(question.pop("metadata"))
        question["kind"] = "context"
        question.update(metadata)
        return question

    def source_question(self, project: str, session_id: str, question_id: str) -> dict:
        questions = self._read(
            """SELECT * FROM questions WHERE project = ? AND session_id = ? AND id = ?
               AND status IN ('answered', 'applied')""", (self.project_key(project), session_id, question_id),
        )
        if not questions:
            raise CoordinationError("来源会话没有这条已回答的记录")
        return self._unpack_question(questions[0])

    def questions(
        self, project: str, session_id: str, *, limit: int = PAGE_SIZE, after: str = "", pending: bool = False,
    ) -> list[dict]:
        questions = self._read(
            """
            SELECT * FROM questions WHERE project = ? AND session_id = ?
              AND (length(id), id) > (length(?), ?)
              AND (NOT ? OR status = 'open' OR (status = 'answered' AND json_extract(metadata, '$.kind') = 'decision'))
            ORDER BY length(id), id LIMIT ?
            """,
            (self.project_key(project), session_id, after, after, pending, limit),
        )
        return [self._unpack_question(question) for question in questions]

    def open_question_count(self, project: str, session_id: str) -> int:
        return self._read(
            "SELECT COUNT(*) AS count FROM questions WHERE project = ? AND session_id = ? AND status = 'open'",
            (self.project_key(project), session_id),
        )[0]["count"]

    def first_working_task(self, project: str, session_id: str) -> str | None:
        """Check the entire session, independent of task list pagination."""
        rows = self._read(
            """SELECT id FROM tasks WHERE project=? AND session_id=? AND status='working'
               ORDER BY length(id), id LIMIT 1""",
            (self.project_key(project), session_id),
        )
        return rows[0]["id"] if rows else None

    def tasks(self, project: str, *, limit: int = -1, after: str = "", active: bool = False) -> list[dict]:
        tasks = self._read(
            """SELECT project, id, title, status, executor, session_id, lease_until, verification,
                      acceptance_evidence, acceptance_criteria, write_scope, blocked_reason,
                      created_at, updated_at, started_at, completed_at, accepted_at
               FROM tasks WHERE project = ? AND (length(id), id) > (length(?), ?)
               AND (NOT ? OR status IN ('todo', 'working')) ORDER BY length(id), id LIMIT ?""",
            (self.project_key(project), after, after, active, limit),
        )
        for task in tasks:
            try:
                task["acceptance_criteria"] = json.loads(task["acceptance_criteria"])
            except (TypeError, json.JSONDecodeError) as exc:
                raise CoordinationError("stored acceptance_criteria is invalid") from exc
        return tasks

    def events(self, project: str, *, limit: int = -1, after: int = 0) -> list[dict]:
        root = self.project_key(project)
        return self._read(
            """SELECT * FROM events WHERE sequence > ? AND (project = ? OR project IN
               (SELECT alias FROM project_aliases WHERE project = ?)) ORDER BY sequence LIMIT ?""",
            (after, root, root, limit),
        )
