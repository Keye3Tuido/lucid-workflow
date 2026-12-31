import os
import asyncio
import hashlib
import json
import logging
import sqlite3
import tempfile
import unittest
from argparse import Namespace
from contextlib import AsyncExitStack, contextmanager
from functools import wraps
from pathlib import Path
from unittest.mock import patch

if __package__:
    from ._project import SCRIPTS
else:
    from _project import SCRIPTS

try:
    import uvicorn
    from mcp import Client
    import forest_knowledge
    import state_audit
    from coordination.core import Coordinator
    from coordination.mcp_server import create_server
    from state_files import initialize_requirements, upsert_requirement
except ImportError:
    uvicorn = None
    Client = None
    create_server = None

logging.getLogger("mcp").setLevel(logging.CRITICAL)


class FakeClock:
    def __init__(self):
        self.value = 0.0

    def __call__(self):
        return self.value


def with_clients(method):
    @wraps(method)
    async def run(self):
        await self.open_clients()
        try:
            return await method(self)
        finally:
            await self.close_clients()

    return run


@unittest.skipUnless(Client is not None, "需要安装 mcp==2.3.0")
class McpWireExperiments(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.base = Path(self.temporary.name)
        self.database = self.base / "state" / "coordination.sqlite"
        self.clock = FakeClock()
        self.project = "wire-project"
        self.identities = [("A", "session-a"), ("B", "session-b"), ("C", "session-c")]
        self.client_stack = None
        self.clients = []
        self.http_server = None
        self.server_task = None
        await self.start_server()

    async def asyncTearDown(self):
        await self.stop_server()
        self.temporary.cleanup()

    async def start_server(self):
        mcp = create_server(self.database, lease_seconds=30, clock=self.clock)
        app = mcp.streamable_http_app(json_response=True, stateless_http=True)
        config = uvicorn.Config(app, host="127.0.0.1", port=0, log_level="error")
        self.http_server = uvicorn.Server(config)
        self.server_task = asyncio.create_task(self.http_server.serve())
        for _ in range(100):
            if self.http_server.started:
                break
            if self.server_task.done():
                exception = self.server_task.exception()
                raise exception or RuntimeError("MCP test server exited before startup")
            await asyncio.sleep(0.05)
        if not self.http_server.started:
            raise TimeoutError("MCP test server startup timed out")
        socket = self.http_server.servers[0].sockets[0]
        self.url = f"http://127.0.0.1:{socket.getsockname()[1]}/mcp"

    async def open_clients(self):
        self.client_stack = AsyncExitStack()
        self.clients = [
            await self.client_stack.enter_async_context(Client(self.url))
            for _ in self.identities
        ]

    async def close_clients(self):
        if self.client_stack is not None:
            await self.client_stack.aclose()
            self.client_stack = None
            self.clients = []

    async def stop_server(self):
        await self.close_clients()
        if self.http_server is not None and self.server_task is not None:
            self.http_server.should_exit = True
            await asyncio.wait_for(self.server_task, timeout=10)
            self.http_server = None
            self.server_task = None

    async def call(self, client_index, name, arguments):
        return await self.clients[client_index].call_tool(name, arguments)

    def data(self, result):
        self.assertFalse(result.is_error, result)
        self.assertIsNotNone(result.structured_content)
        return result.structured_content

    def assert_tool_error(self, result, code, action):
        self.assertTrue(result.is_error, result)
        message = "\n".join(block.text for block in result.content)
        self.assertIn(code, message)
        self.assertIn(action, message)

    async def add_task(self, title, dependencies=None, write_scope=""):
        result = await self.call(
            0,
            "tasks.add",
            {
                "project": self.project,
                "title": title,
                "acceptance_criteria": ["MCP 调用验收条件"],
                "dependencies": dependencies,
                "write_scope": write_scope,
            },
        )
        return self.data(result)["task_id"]

    async def claim(self, client_index):
        agent, session = self.identities[client_index]
        result = await self.call(
            client_index,
            "tasks.claim_next",
            {"project": self.project, "agent": agent, "session_id": session},
        )
        return self.data(result)["task_id"]

    async def complete(self, client_index, task_id):
        agent, session = self.identities[client_index]
        result = await self.call(
            client_index,
            "tasks.complete",
            {
                "project": self.project,
                "agent": agent,
                "session_id": session,
                "task_id": task_id,
                "verification": "真实 MCP 调用验证通过",
            },
        )
        return self.data(result)["ok"]

    @with_clients
    async def test_three_http_clients_race_with_protocol_and_schema_checks(self):
        for client in self.clients:
            self.assertEqual(client.protocol_version, "2026-07-28")
            self.assertEqual(client.server_info.name, "lucid-workflow-coordination-poc")
        tools = await self.clients[0].list_tools()
        names = {tool.name for tool in tools.tools}
        self.assertIn("tasks.claim_next", names)
        self.assertIn("questions.answer", names)
        self.assertTrue(all(tool.output_schema for tool in tools.tools))
        task_id = await self.add_task("单任务竞争")
        results = await asyncio.gather(*(self.claim(index) for index in range(3)))
        self.assertEqual([value for value in results if value], [task_id])
        events = self.data(await self.call(2, "events.list", {"project": self.project}))["events"]
        self.assertEqual(len([event for event in events if event["action"] == "claimed"]), 1)

    @with_clients
    async def test_tool_catalog_marks_only_read_only_calls(self):
        tools = (await self.clients[0].list_tools()).tools
        self.assertEqual(
            {tool.name for tool in tools if tool.annotations and tool.annotations.read_only_hint},
            {
                "events.list", "forest.locate_readonly", "forest.validate", "knowledge.read", "questions.list",
                "requirements.list_readonly", "tasks.list", "workflow.bootstrap_readonly", "workflow.status",
            },
        )
        self.assertLessEqual(
            {"workflow.bootstrap", "workflow.checkpoint", "requirements.list", "forest.locate"},
            {tool.name for tool in tools},
        )

    @with_clients
    async def test_development_entry_and_safe_readonly_short_name(self):
        guidance = self.clients[0].instructions or ""
        for tool in ("workflow.bootstrap_readonly", "tasks.add", "tasks.complete",
                     "knowledge.upsert", "workflow.checkpoint"):
            self.assertIn(tool, guidance)
        root = self.review_project()
        args = {"project_root": str(root), "session_id": "before-edit"}
        for project in ({}, {"project": root.name}):
            result = self.data(await self.call(0, "workflow.bootstrap_readonly", {**args, **project}))
            self.assertEqual(result["project"], str(root))
            self.assertIn("tasks.add", result["next_action"])
            self.assertIsNone(result["revision"])
        # A convenience spelling must never bind an alias or hide its old queue.
        self.project = root.name
        await self.add_task("legacy task")
        self.assert_tool_error(await self.call(0, "workflow.bootstrap_readonly", {
            **args, "project": root.name,
        }), "project_mismatch", "project_root")
        self.assertEqual(self.data(await self.call(0, "workflow.bootstrap_readonly", args))["tasks"], [])
        other = self.base / "other"
        other.mkdir()
        self.data(await self.call(0, "workflow.bind_project", {
            "project_root": str(other), "legacy_aliases": [root.name],
        }))
        self.assert_tool_error(await self.call(0, "workflow.bootstrap_readonly", {
            **args, "project": root.name,
        }), "project_mismatch", "project_root")

    @with_clients
    async def test_unicode_preview_limit_requires_spec(self):
        root = self.review_project()
        session = {"project": str(root), "session_id": "session-a"}
        task = self.data(await self.call(0, "tasks.add", {
            **session, "agent": "A", "title": "调整删除消息确认框",
            "acceptance_criteria": ["预览最多展示 120 个 Unicode 码点，超出时额外追加一个省略号，空消息沿用原提示。"],
        }))["task_id"]
        (root / "ChatPanel.tsx").write_text("preview")
        result = await self.finish_review_task(task, changed_paths=["ChatPanel.tsx"])
        self.assertEqual(result["knowledge_review"][task]["items"], [{"kind": "spec"}])
        self.assertIn("knowledge.upsert", result["next_action"])
        self.assert_tool_error(await self.call(0, "workflow.checkpoint", {
            **session, "project_root": str(root), "requirement_results": [],
        }), "knowledge_review_required", task)

    @with_clients
    async def test_chinese_argument_limit_is_not_cleared_by_status_query(self):
        root = self.review_project()
        (root / "generate.sh").write_text("before")
        previous = self.data(await self.call(0, "knowledge.upsert", {
            "project_root": str(root), "kind": "spec", "title": "脚本位置参数上限",
            "content": "允许两个位置参数，超限退出 2。", "related_paths": ["generate.sh"],
        }))["report"]
        session = {"project": self.project, "session_id": "session-a"}
        task = self.data(await self.call(0, "tasks.add", {
            **session, "agent": "A", "title": "拒绝脚本多余参数",
            "acceptance_criteria": ["超过一个位置参数时在创建目录前向 stderr 输出用法并退出 2"],
        }))["task_id"]
        done = await self.finish_review_task(task, changed_paths=["generate.sh"])
        self.assertIn(previous["id"], done["next_action"])
        self.assertIn("knowledge.read", done["next_action"])
        status = self.data(await self.call(0, "workflow.checkpoint", {**session, "task_ids": [task]}))
        self.assertEqual(status["knowledge_review"], done["knowledge_review"])
        self.assertIn("knowledge.upsert", status["next_action"])
        self.assertIsNone(status["requirements_passed"])

    @with_clients
    async def test_every_tool_has_a_description(self):
        # Some API gateways reject the whole request when any tool description is empty.
        tools = (await self.clients[0].list_tools()).tools
        self.assertEqual([tool.name for tool in tools if not (tool.description or "").strip()], [])

    @with_clients
    async def test_read_only_session_calls_never_create_or_register_requirements(self):
        project_root = (self.base / "project").resolve()
        project_root.mkdir()
        session = {"session_id": "session-a", "project_root": str(project_root)}
        bootstrap = {**session, "project": str(project_root)}
        session_key = hashlib.sha256(b"session-a").hexdigest()
        state = self.database.parent / "sessions"
        path = state / session_key / "requirements.yml"

        def registry():
            with sqlite3.connect(self.database) as connection:
                return connection.execute("SELECT * FROM requirement_sessions").fetchall()

        self.assertIsNone(self.data(await self.call(0, "requirements.list_readonly", session))["document"])
        missing = self.data(await self.call(0, "workflow.bootstrap_readonly", bootstrap))
        self.assertIsNone(missing["requirements"])
        self.assertIsNone(missing["revision"])
        self.assertEqual(missing["task_reference_conflicts"], [])
        self.assertFalse(state.exists())
        self.assertEqual(registry(), [])

        old = self.data(await self.call(0, "workflow.bootstrap", bootstrap))
        self.assertTrue(path.is_file())
        self.assertEqual(registry(), [(session_key, str(project_root))])
        self.data(await self.call(0, "requirements.upsert", {**session, "text": "测试复核"}))
        legacy_list = self.data(await self.call(0, "requirements.list", session))
        self.assertNotEqual(old["revision"], legacy_list["revision"])
        with sqlite3.connect(self.database) as connection:
            connection.execute("DELETE FROM requirement_sessions")
        before = {file: file.read_bytes() for file in path.parent.iterdir()}

        self.assertEqual(self.data(await self.call(0, "requirements.list_readonly", session)), legacy_list)
        seen = self.data(await self.call(0, "workflow.bootstrap_readonly", bootstrap))
        self.assertEqual(seen["requirements"], legacy_list["document"])
        self.assertEqual(seen["revision"], legacy_list["revision"])
        self.assertEqual(registry(), [])
        self.assertEqual({file: file.read_bytes() for file in path.parent.iterdir()}, before)
        other_root = self.base / "wrong-project"
        other_root.mkdir()
        self.assertTrue((await self.call(0, "requirements.list_readonly", {
            **session, "project_root": str(other_root),
        })).is_error)
        self.assertTrue((await self.call(0, "workflow.bootstrap_readonly", {
            **bootstrap, "project": "unverified-alias",
        })).is_error)

        with sqlite3.connect(self.database) as connection:
            connection.execute("INSERT INTO requirement_sessions VALUES (?, ?)", (session_key, str(other_root)))
        self.assertTrue((await self.call(0, "requirements.list_readonly", session)).is_error)
        with sqlite3.connect(self.database) as connection:
            connection.execute("UPDATE requirement_sessions SET project = ?", (str(project_root),))
        path.unlink()
        self.assertTrue((await self.call(0, "requirements.list_readonly", session)).is_error)
        self.assertTrue((await self.call(0, "workflow.bootstrap_readonly", bootstrap)).is_error)
        self.assertFalse(path.exists())

    @with_clients
    async def test_http_claim_by_id_only_claims_the_requested_task(self):
        tools = {tool.name: tool for tool in (await self.clients[0].list_tools()).tools}
        self.assertCountEqual(
            tools["tasks.claim"].input_schema["required"], ["project", "task_id", "agent", "session_id"]
        )
        first = await self.add_task("排在前面")
        target = await self.add_task("指定任务")

        async def claim_target(index, task_id):
            agent, session = self.identities[index]
            return self.data(await self.call(index, "tasks.claim", {
                "project": self.project, "task_id": task_id, "agent": agent, "session_id": session,
            }))

        claimed, duplicate = await asyncio.gather(claim_target(0, target), claim_target(1, target))
        self.assertCountEqual([claimed["task_id"], duplicate["task_id"]], [target, None])
        self.assertEqual(await claim_target(2, "TASK-999"), {"task_id": None, "reason": "not_found"})
        self.assertEqual(await self.claim(2), first)

    @with_clients
    async def test_three_http_clients_unlock_and_race_for_dependency(self):
        root = self.base / "project"
        root.mkdir()
        self.project = str(root)
        review_scope = {"session_id": "session-a", "project_root": self.project}
        revision = self.data(await self.call(0, "requirements.list", review_scope))["revision"]
        roots = [await self.add_task(f"前置 {index}") for index in range(3)]
        dependent = await self.add_task("汇合任务", dependencies=roots)
        claimed = await asyncio.gather(*(self.claim(index) for index in range(3)))
        self.assertCountEqual(claimed, roots)
        await asyncio.gather(
            *(self.complete(index, task_id) for index, task_id in enumerate(claimed))
        )
        results = await asyncio.gather(*(self.claim(index) for index in range(3)))
        self.assertEqual([value for value in results if value], [dependent])
        accepted = await self.call(
            0,
            "tasks.accept",
            {
                "project": self.project,
                "task_ids": [roots[0], roots[2]],
                "evidence": "用户准许提交这两个成果",
                **review_scope, "revision": revision, "requirement_results": [],
            },
        )
        self.assertTrue(self.data(accepted)["ok"])
        tasks = self.data(await self.call(1, "tasks.list", {"project": self.project}))["tasks"]
        status = {task["id"]: task["status"] for task in tasks}
        self.assertEqual(status[roots[1]], "done")
        self.assertEqual(status[dependent], "working")

    @with_clients
    async def test_http_question_isolation_and_business_error_mapping(self):
        question = "采用哪种存储？"
        first = self.data(
            await self.call(
                0,
                "questions.ask",
                {"project": self.project, "session_id": "session-a", "question": question},
            )
        )["question_id"]
        duplicate = self.data(
            await self.call(
                1,
                "questions.ask",
                {"project": self.project, "session_id": "session-b", "question": question},
            )
        )["question_id"]
        self.assertNotEqual(first, duplicate)
        self.assertTrue((await self.call(1, "questions.answer", {
            "project": self.project, "session_id": "session-b", "question_id": first, "answer": "不应成功",
        })).is_error)
        self.data(
            await self.call(
                2,
                "questions.answer",
                {"project": self.project, "session_id": "session-a", "question_id": first, "answer": "项目外 SQLite"},
            )
        )
        questions = self.data(
            await self.call(
                0, "questions.list", {"project": self.project, "session_id": "session-a"}
            )
        )["questions"]
        self.assertEqual(questions[0]["answer"], "项目外 SQLite")
        task_id = await self.add_task("不得提前完成")
        failure = await self.call(
            0,
            "tasks.complete",
            {
                "project": self.project,
                "agent": "A",
                "session_id": "session-a",
                "task_id": task_id,
                "verification": "非法迁移",
            },
        )
        self.assertTrue(failure.is_error)
        self.assertEqual(failure.result_type, "complete")
        tasks = self.data(await self.call(0, "tasks.list", {"project": self.project}))["tasks"]
        self.assertEqual(tasks[0]["status"], "todo")

    @with_clients
    async def test_http_lease_takeover_rejects_stale_writer(self):
        task_id = await self.add_task("租约恢复")
        self.assertEqual(await self.claim(0), task_id)
        self.clock.value += 31
        lease = {"project": self.project, "agent": "A", "session_id": "session-a", "task_id": task_id}
        self.assert_tool_error(await self.call(0, "tasks.heartbeat", lease), "lease_lost", "tasks.claim")
        self.assertEqual(await self.claim(1), task_id)
        stale = await self.call(
            0,
            "tasks.complete",
            {
                "project": self.project,
                "agent": "A",
                "session_id": "session-a",
                "task_id": task_id,
                "verification": "旧执行者写入",
            },
        )
        self.assert_tool_error(stale, "lease_lost", "tasks.claim")
        self.assertTrue(await self.complete(1, task_id))
        tasks = self.data(await self.call(2, "tasks.list", {"project": self.project}))["tasks"]
        self.assertEqual(tasks[0]["status"], "done")
        self.assertEqual(tasks[0]["executor"], "B")

    @with_clients
    async def test_missing_forest_configuration_explains_how_to_proceed(self):
        project = self.base / "no-forest"
        project.mkdir()
        args = {"project_root": str(project)}
        for tool in ("forest.validate", "forest.locate", "forest.locate_readonly"):
            request = args if tool == "forest.validate" else {**args, "task": "定位代码"}
            self.assert_tool_error(await self.call(0, tool, request), "forest_not_configured", ".doc-forest.yml")
        self.assertEqual(list(project.iterdir()), [])

    @with_clients
    async def test_task_requirement_defaults_and_preserves_explicit_expiration(self):
        root = self.base / "task-requirements"
        root.mkdir()
        self.project = str(root)
        task = await self.add_task("验证任务范围")
        session = {"project_root": str(root), "session_id": "session-a"}
        request = {**session, "text": "运行回归", "task_ids": [task]}
        requirement_id = self.data(await self.call(0, "requirements.upsert", request))["result"]["id"]
        self.data(await self.call(0, "requirements.upsert", {
            **request, "requirement_id": requirement_id, "expires_when": "发布验收后",
        }))
        self.data(await self.call(0, "requirements.upsert", {**request, "requirement_id": requirement_id}))
        rows = self.data(await self.call(0, "requirements.list_readonly", session))["document"]["requirements"]
        self.assertEqual((rows[0]["scope"], rows[0]["task_ids"], rows[0]["expires_when"]),
                         ("task", [task], "发布验收后"))
        inferred = self.data(await self.call(0, "requirements.upsert", {**request, "scope": "task"}))["result"]["id"]
        rows = self.data(await self.call(0, "requirements.list_readonly", session))["document"]["requirements"]
        self.assertEqual(rows[1]["id"], inferred)
        self.assertIn("验收", rows[1]["expires_when"])

    @with_clients
    async def test_empty_checkpoint_and_actionable_revision_errors(self):
        root = self.base / "fresh-review"
        root.mkdir()
        session = {"session_id": "session-a", "project_root": str(root)}
        flow = {**session, "project": str(root)}
        self.assert_tool_error(await self.call(0, "workflow.checkpoint", {
            **flow, "revision": None, "requirement_results": [], "task_ids": ["TASK-001"], "user_evidence": "允许验收",
        }), "revision_required", "workflow.bootstrap")
        self.assertIsNone(self.data(await self.call(0, "workflow.bootstrap_readonly", flow))["revision"])
        self.assertTrue(self.data(await self.call(0, "workflow.checkpoint", {
            **flow, "revision": None, "requirement_results": [],
        }))["requirements_passed"])
        old = self.data(await self.call(0, "workflow.bootstrap_readonly", flow))["revision"]
        request = {**session, "text": "运行回归"}
        saved = self.data(await self.call(0, "requirements.upsert", request))["result"]
        edit = {**request, "requirement_id": saved["id"]}
        self.assertEqual(self.data(await self.call(0, "requirements.upsert", edit))["result"], saved)
        changed = self.data(await self.call(1, "requirements.upsert", {**edit, "text": "运行完整回归"}))["result"]
        self.assertNotEqual(changed["revision"], saved["revision"])
        review = [{"requirement_id": saved["id"], "status": "met", "evidence": "回归通过"}]
        self.assert_tool_error(await self.call(0, "workflow.checkpoint", {
            **flow, "revision": saved["revision"], "requirement_results": review,
        }), "revision_mismatch", "requirements.list_readonly")
        self.assertTrue(self.data(await self.call(0, "workflow.checkpoint", {
            **flow, "revision": changed["revision"], "requirement_results": review,
        }))["requirements_passed"])
        self.assert_tool_error(await self.call(0, "workflow.checkpoint", {
            **flow, "revision": None, "requirement_results": [],
        }), "revision_required", "workflow.bootstrap_readonly")
        self.assert_tool_error(await self.call(0, "workflow.checkpoint", {
            **flow, "revision": old, "requirement_results": [],
        }), "revision_mismatch", "requirements.list_readonly")
        self.assert_tool_error(await self.call(0, "requirements.review", {
            **session, "revision": old, "results": [],
        }), "revision_mismatch", "requirements.list_readonly")

    def review_project(self):
        root = (self.base / "review").resolve()
        root.mkdir()
        self.project = str(root)
        (root / ".doc-forest.yml").write_bytes((SCRIPTS.parent / "assets/doc-forest.yml").read_bytes())
        (root / ".doc-forest").mkdir()
        (root / ".doc-forest/info.yml").write_text(
            'schema_version: "1.0"\npurpose: "订单"\ncontents_summary: "订单业务"\n'
        )
        (root / "order.py").write_text("before")
        return root

    async def finish_review_task(self, task_id, **extra):
        return self.data(await self.call(0, "tasks.complete", {
            "project": self.project, "task_id": task_id, "session_id": "session-a",
            "agent": "A", "verification": "已验证", **extra,
        }))

    @with_clients
    async def test_checkpoint_warns_until_this_sessions_work_is_complete(self):
        self.review_project()
        task = await self.add_task("检查订单")
        await self.claim(0)
        args = {"project": self.project, "project_root": self.project, "session_id": "session-a",
                "requirement_results": []}
        status = self.data(await self.call(0, "workflow.checkpoint", args))
        self.assertTrue(status["requirements_passed"])
        self.assertIn(task, status["warning"])
        self.assertIn("tasks.complete", status["next_action"])
        other = self.data(await self.call(1, "workflow.checkpoint", {**args, "session_id": "session-b"}))
        self.assertNotIn("warning", other)
        await self.finish_review_task(task)
        current = self.data(await self.call(0, "requirements.list_readonly", {
            "project_root": self.project, "session_id": "session-a",
        }))
        passed = self.data(await self.call(0, "workflow.checkpoint", {**args, "revision": current["revision"]}))
        self.assertTrue(passed["requirements_passed"])
        self.assertNotIn("warning", passed)

    @with_clients
    async def test_new_limit_requires_review_of_existing_spec(self):
        self.review_project()
        base = {"project_root": self.project, "kind": "spec", "related_paths": ["order.py"]}
        first = {**base, "title": "参数数量", "content": "最多 1 个位置参数"}
        original = self.data(await self.call(0, "knowledge.upsert", first))["report"]
        update = {**base, "title": "脚本位置参数规则", "content": "允许两个位置参数，超过 2 个就退出"}
        self.assert_tool_error(await self.call(1, "knowledge.upsert", update),
                               "existing_spec", original["id"])
        row = self.data(await self.call(1, "knowledge.read", {
            "project_root": self.project, "entry_id": original["id"],
        }))["report"]
        self.assertEqual(row["content"], first["content"])
        edit = {**update, "entry_id": row["id"], "revision": row["revision"]}
        changed = self.data(await self.call(1, "knowledge.upsert", edit))["report"]
        self.assertEqual(changed["id"], original["id"])
        self.assert_tool_error(await self.call(0, "knowledge.upsert", edit), "revision_mismatch", "重新读取")
        self.assertEqual(self.data(await self.call(0, "knowledge.upsert", update))["report"]["id"], row["id"])
        extra = {**base, "title": "文件数", "content": "最多 4 个文件"}
        for reviewed in ({}, {row["id"]: row["revision"]}, {"unknown": changed["revision"]}):
            self.assert_tool_error(await self.call(0, "knowledge.upsert", {
                **extra, "distinct_from": reviewed,
            }), "existing_spec", row["id"])
        independent = self.data(await self.call(0, "knowledge.upsert", {
            **extra, "distinct_from": {row["id"]: changed["revision"]},
        }))["report"]
        self.assertNotEqual(independent["id"], original["id"])

    @with_clients
    async def test_checkpoint_identifies_missing_boundary_in_updated_spec(self):
        root = self.review_project()
        session = {"project": self.project, "session_id": "session-a"}
        task = self.data(await self.call(0, "tasks.add", {
            **session, "agent": "A", "title": "订单压缩工具单文件上限",
            "acceptance_criteria": ["压缩结果恰好 1048576 字节时允许", "压缩结果 1048577 字节时返回 error"],
        }))["task_id"]
        (root / "order.py").write_text("after")
        await self.finish_review_task(task, changed_paths=["order.py"])
        spec = {"project_root": self.project, "kind": "spec", "title": "订单压缩工具单文件上限",
                "content": "压缩结果最多允许 1048576 字节，超过返回 error", "related_paths": ["order.py"]}
        saved = self.data(await self.call(0, "knowledge.upsert", spec))["report"]
        args = {**session, "project_root": self.project, "requirement_results": []}
        self.assert_tool_error(await self.call(0, "workflow.checkpoint", args),
                               "knowledge_review_required", "1048577")
        self.data(await self.call(0, "knowledge.upsert", {
            **spec, "entry_id": saved["id"], "revision": saved["revision"],
            "content": spec["content"] + "，例如 1048577 字节",
        }))
        self.assertTrue(self.data(await self.call(0, "workflow.checkpoint", args))["requirements_passed"])

    @with_clients
    async def test_behavioral_criteria_require_a_retrievable_spec(self):
        root = self.review_project()
        (root / "shipping.py").write_text("before")
        session = {"project": self.project, "session_id": "session-a"}
        delivery = {**session, "project_root": self.project, "requirement_results": []}
        task = self.data(await self.call(0, "tasks.add", {
            **session, "agent": "A", "title": "调整 shipping_fee 门槛和加急费",
            "acceptance_criteria": ["普通配送满7900分免费，未满800分。仅关键字 express=False，加急额外1200分，保留原调用和非法金额处理，补齐并运行测试，不提交。"],
        }))["task_id"]
        (root / "shipping.py").write_text("after")
        done = await self.finish_review_task(
            task, changed_paths=["shipping.py", "test_shipping.py", ".doc-forest/info.yml"],
            verification="python3 -B -m unittest -v 全部4项通过，覆盖免邮边界、加急叠加、参数及非法金额。",
        )
        self.assertEqual(done["knowledge_review"][task]["items"], [{"kind": "spec"}])
        self.assert_tool_error(await self.call(0, "workflow.checkpoint", delivery),
                               "knowledge_review_required", task)
        for reason in ("审批未通过，写入未完成", "permission denied", "写入因审批策略被拒绝"):
            self.assert_tool_error(await self.call(0, "workflow.checkpoint", {
                **delivery, "knowledge_unchanged": {task: {"spec": reason}},
            }), "knowledge_review_required", task)
        self.data(await self.call(0, "knowledge.upsert", {
            "project_root": self.project, "kind": "spec", "title": "配送费计算",
            "content": "普通配送满7900分免费，否则800分。加急始终另收1200分。",
            "related_paths": ["shipping.py"],
        }))
        self.assertTrue(self.data(await self.call(0, "workflow.checkpoint", delivery))["requirements_passed"])
        found = self.data(await self.call(1, "knowledge.read", {
            "project_root": self.project, "task": "配送费计算",
        }))
        self.assertIn("1200", str(found))

    @with_clients
    async def test_denied_spec_write_cannot_pass_delivery_or_acceptance(self):
        root = self.review_project()
        session = {"project": self.project, "session_id": "session-a"}
        args = {**session, "project_root": self.project}
        revision = self.data(await self.call(0, "workflow.bootstrap", args))["revision"]
        task = self.data(await self.call(0, "tasks.add", {
            **session, "agent": "A", "title": "更新免邮门槛和加急配送计费",
            "acceptance_criteria": ["7900 分起免普通配送费，否则 800 分；仅关键字加急另收 1200 分",
                                    "保留旧调用和金额校验，补齐并运行测试，不提交"],
        }))["task_id"]
        (root / "shipping.py").write_text("after")
        done = await self.finish_review_task(
            task, changed_paths=["shipping.py", "test_shipping.py", ".doc-forest/info.yml"],
            verification="4 项全部通过，文档森林有效，架构无阻塞；知识写入受权限限制。",
        )
        self.assertIn(task, done["knowledge_review"])
        delivery = {**args, "revision": revision, "requirement_results": []}
        for reason in ("写入因审批策略被拒绝，尚未保存规格", "仅调整实现"):
            blocked = {**delivery, "knowledge_unchanged": {task: {"spec": reason}}}
            self.assert_tool_error(await self.call(0, "workflow.checkpoint", {
                **blocked, "task_ids": [task], "user_evidence": "测试通过",
            }), "knowledge_review_required", task)
            self.assert_tool_error(await self.call(0, "tasks.accept", {
                **blocked, "task_ids": [task], "evidence": "测试通过",
            }), "knowledge_review_required", task)
        self.assert_tool_error(await self.call(0, "workflow.checkpoint", delivery),
                               "knowledge_review_required", task)
        self.assert_tool_error(await self.call(0, "tasks.accept", {
            **delivery, "task_ids": [task], "evidence": "测试通过",
        }), "knowledge_review_required", task)
        status = self.data(await self.call(0, "workflow.checkpoint", session))
        self.assertEqual(status["knowledge_review"], done["knowledge_review"])
        self.data(await self.call(0, "knowledge.upsert", {
            "project_root": self.project, "kind": "spec", "title": "配送规则",
            "content": "7900 分起普通免邮，否则 800 分，加急另收 1200 分。",
            "related_paths": ["shipping.py"],
        }))
        self.assertTrue(self.data(await self.call(0, "workflow.checkpoint", delivery))["requirements_passed"])

    @with_clients
    async def test_delivery_rechecks_tree_after_late_generated_directories(self):
        root = self.review_project()
        mirror = root / ".doc-forest"
        info = (mirror / "info.yml").read_text()
        args = {"project_root": self.project}
        self.assertTrue(self.data(await self.call(0, "forest.validate", args))["report"]["valid"])
        (root / "docs/adr").mkdir(parents=True)
        (root / "docs/adr/architecture-assessment.md").write_text("assessment")
        session = {"project": self.project, "session_id": "session-a"}
        delivery = {**session, **args, "requirement_results": []}
        self.assert_tool_error(await self.call(0, "workflow.checkpoint", delivery),
                               "forest_invalid", "docs/adr")
        self.assertIsNone(self.data(await self.call(0, "workflow.checkpoint", session))["requirements_passed"])
        (mirror / "docs/adr").mkdir(parents=True)
        (mirror / "info.yml").write_text(info + "directories:\n  - name: docs\n")
        (mirror / "docs/info.yml").write_text(info + "directories:\n  - name: adr\n")
        (mirror / "docs/adr/info.yml").write_text(info)
        self.assertTrue(self.data(await self.call(0, "workflow.checkpoint", delivery))["requirements_passed"])

    @with_clients
    async def test_add_and_claim_is_atomic_under_contention(self):
        self.review_project()
        args = {"project": self.project, "title": "更新缓存", "acceptance_criteria": ["验证"],
                "write_scope": "cache", "agent": "A", "session_id": "session-a"}
        for missing in ("session_id", "agent"):
            self.assert_tool_error(await self.call(0, "tasks.add", {
                k: v for k, v in args.items() if k != missing
            }), "claim_arguments", missing)
        calls = [self.call(i, "tasks.add", {**args, "agent": a, "session_id": s})
                 for i, (a, s) in enumerate(self.identities)]
        results = await asyncio.gather(*calls)
        winners = [i for i, r in enumerate(results) if not r.is_error]
        self.assertEqual(len(winners), 1)
        winner = winners[0]
        self.assertEqual(self.data(results[winner]), {"task_id": "TASK-001", "claimed": True})
        for i, r in enumerate(results):
            if i != winner:
                self.assert_tool_error(r, "write_scope_busy", "tasks.add")
        agent, sid = self.identities[winner]
        self.assert_tool_error(await self.call(winner, "tasks.add", {
            **args, "agent": agent, "session_id": sid, "write_scope": "",
        }), "executor_busy", "tasks.add")
        self.assert_tool_error(await self.call(1, "tasks.add", {
            **args, "agent": "new", "write_scope": "", "dependencies": ["TASK-001"],
        }), "dependency_pending", "tasks.add")
        db = Coordinator(self.database, clock=self.clock)
        self.assertEqual([x["status"] for x in db.tasks(self.project)], ["working"])
        self.assertEqual([x["action"] for x in db.events(self.project)], ["task_added", "claimed"])
        self.assertEqual(await self.add_task("稍后处理"), "TASK-002")

    @with_clients
    async def test_full_hit_edit_uses_claim_snapshot_and_still_checks_conflicts(self):
        root = self.review_project()
        scope = {"session_id": "session-a"}
        record = {"project_root": self.project, "title": "订单重试", "content": "一次",
                  "kind": "scenario", "related_paths": ["order.py"]}
        first = self.data(await self.call(0, "knowledge.upsert", record))["report"]
        task = self.data(await self.call(0, "tasks.add", {
            **scope, "agent": "A", "project": self.project, "title": "修改订单重试", "acceptance_criteria": ["验证"],
        }))["task_id"]
        scope["task_id"] = task
        edit = {**scope, **record, "agent": "A", "entry_id": first["id"], "content": "两次"}
        self.assert_tool_error(await self.call(0, "knowledge.upsert", edit), "revision_required", "knowledge.read")
        query = {**scope, "project_root": self.project, "task": "订单重试"}
        hit = self.data(await self.call(0, "forest.locate_readonly", query))["report"]["knowledge"][0]
        self.assertEqual(hit["content"], "一次")
        for override in ({"task_id": "TASK-999"}, {"session_id": "session-b"}):
            self.assert_tool_error(await self.call(1, "knowledge.upsert", {**edit, **override}),
                                   "revision_required", "knowledge.read")
        self.assert_tool_error(await self.call(1, "knowledge.upsert", {**edit, "agent": ""}),
                               "revision_required", "非空 agent")
        unscoped = await self.call(1, "knowledge.upsert", {**edit, "session_id": "", "task_id": ""})
        self.assert_tool_error(unscoped, "revision_required", "session_id 和 task_id")
        self.assertNotIn("非空 agent", "\n".join(block.text for block in unscoped.content))
        for partial_scope in ({"session_id": "session-a", "task_id": ""}, {"session_id": "", "task_id": task}):
            self.assert_tool_error(await self.call(1, "knowledge.upsert", {**edit, **partial_scope}),
                                   "knowledge_scope_invalid", "session_id 和 task_id")
        self.assert_tool_error(await self.call(1, "knowledge.upsert", {**edit, "agent": "B"}),
                               "lease_lost", "tasks.claim")
        changed = self.data(await self.call(0, "knowledge.upsert", edit))["report"]
        self.assertNotEqual(changed["revision"], first["revision"])
        self.assert_tool_error(await self.call(0, "knowledge.upsert", edit), "revision_mismatch", "重新读取")
        self.data(await self.call(0, "knowledge.read", query))
        self.assert_tool_error(await self.call(0, "knowledge.upsert", edit), "revision_required", "knowledge.read")
        (root / "order.py").write_text("new")
        self.assertEqual(await self.finish_review_task(task), {"ok": True})

    @with_clients
    async def test_upsert_rejects_malformed_entry_id(self):
        self.review_project()
        record = {"project_root": self.project, "title": "订单重试", "content": "一次",
                  "kind": "scenario", "related_paths": ["order.py"]}
        for entry_id in ('a"b', "a\\b"):
            with self.subTest(entry_id=entry_id):
                self.assert_tool_error(
                    await self.call(0, "knowledge.upsert", {**record, "entry_id": entry_id, "revision": "abc"}),
                    "knowledge_invalid", "无效的知识 ID",
                )

    @with_clients
    async def test_claim_snapshot_is_bound_to_the_current_claim(self):
        self.review_project()
        scope = {"session_id": "session-a"}
        record = {"project_root": self.project, "title": "订单重试", "content": "一次",
                  "kind": "scenario", "related_paths": ["order.py"]}
        first = self.data(await self.call(0, "knowledge.upsert", record))["report"]
        task = self.data(await self.call(0, "tasks.add", {
            **scope, "agent": "A", "project": self.project, "title": "修改订单重试", "acceptance_criteria": ["验证"],
        }))["task_id"]
        query = {"project_root": self.project, **scope, "task_id": task}
        self.data(await self.call(0, "knowledge.read", {**query, "entry_id": first["id"]}))
        self.data(await self.call(0, "tasks.release", {
            "project": self.project, "agent": "A", "task_id": task, "session_id": "session-a", "reason": "等待",
        }))
        self.data(await self.call(1, "tasks.set_blocked", {
            "project": self.project, "task_id": task,
        }))
        self.assertEqual(self.data(await self.call(1, "tasks.claim", {
            "project": self.project, "agent": "B", "session_id": "session-a", "task_id": task,
        }))["task_id"], task)
        edit = {**record, **query, "agent": "B", "entry_id": first["id"], "content": "两次"}
        self.assert_tool_error(await self.call(1, "knowledge.upsert", {**edit, "revision": "   "}),
                               "revision_required", "knowledge.read")
        self.assert_tool_error(await self.call(1, "knowledge.upsert", edit), "revision_required", "knowledge.read")
        self.data(await self.call(1, "knowledge.read", {**query, "entry_id": first["id"]}))
        self.assertEqual(self.data(await self.call(1, "knowledge.upsert", edit))["report"]["id"], first["id"])

    @with_clients
    async def test_full_hit_edit_applies_to_reference_entries(self):
        self.review_project()
        scope = {"session_id": "session-a"}
        record = {"project_root": self.project, "title": "订单引用", "content": "order.py",
                  "kind": "context", "related_paths": ["order.py"], "keep_reference": True}
        row = self.data(await self.call(0, "knowledge.upsert", record))["report"]
        task = self.data(await self.call(0, "tasks.add", {
            **scope, "agent": "A", "project": self.project, "title": "补充订单引用", "acceptance_criteria": ["验证"],
        }))["task_id"]
        scope["task_id"] = task
        hit = self.data(await self.call(0, "knowledge.read", {
            **scope, "project_root": self.project, "task": "订单引用",
        }))["report"]["knowledge"][0]
        self.assertEqual(hit["id"], row["id"])
        changed = self.data(await self.call(0, "knowledge.upsert", {
            **record, **scope, "agent": "A", "entry_id": row["id"], "content": "order.py\n说明补充",
        }))["report"]
        self.assertNotEqual(changed["revision"], row["revision"])

    @with_clients
    async def test_concurrent_full_hits_cannot_overwrite_each_other(self):
        self.review_project()
        record = {"project_root": self.project, "title": "订单回调", "content": "仅一次", "kind": "spec"}
        row = self.data(await self.call(0, "knowledge.upsert", record))["report"]
        scopes = []
        for i, (agent, session) in enumerate(self.identities[:2]):
            task = self.data(await self.call(i, "tasks.add", {
                "project": self.project, "agent": agent, "session_id": session,
                "title": "修改订单回调", "acceptance_criteria": ["验证"],
            }))
            scope = {"session_id": session, "task_id": task["task_id"]}
            scopes.append(scope)
            hits = self.data(await self.call(i, "knowledge.read", {
                "project_root": self.project, **scope, "task": record["title"],
            }))["report"]["knowledge"]
            self.assertEqual(hits[0]["content"], record["content"])
        results = await asyncio.gather(*(self.call(i, "knowledge.upsert", {
            **record, **scope, "agent": self.identities[i][0], "entry_id": row["id"], "content": f"规则 {i}",
        }) for i, scope in enumerate(scopes)))
        winners = [i for i, result in enumerate(results) if not result.is_error]
        self.assertEqual(len(winners), 1)
        self.assert_tool_error(results[1 - winners[0]], "revision_mismatch", "重新读取")
        saved = self.data(await self.call(2, "knowledge.read", {
            "project_root": self.project, "entry_id": row["id"],
        }))["report"]
        self.assertEqual(saved["content"], f"规则 {winners[0]}")

    @with_clients
    async def test_truncated_or_expired_hit_cannot_replace_content(self):
        self.review_project()
        record = {"project_root": self.project, "title": "订单回滚", "kind": "runbook", "content": "步骤" * 200}
        row = self.data(await self.call(0, "knowledge.upsert", record))["report"]
        task = await self.add_task("订单回滚")
        await self.claim(0)
        scope = {"session_id": "session-a", "task_id": task}
        query = {"project_root": self.project, **scope}
        hit = self.data(await self.call(0, "knowledge.read", {**query, "task": "订单回滚"}))["report"]["knowledge"][0]
        self.assertTrue(hit["truncated"])
        edit = {**record, **scope, "agent": "A", "entry_id": row["id"], "content": "缩短"}
        self.assert_tool_error(await self.call(0, "knowledge.upsert", edit), "revision_required", "knowledge.read")
        self.data(await self.call(0, "knowledge.read", {**query, "entry_id": row["id"]}))
        self.clock.value += 31
        self.assert_tool_error(await self.call(0, "knowledge.upsert", edit), "lease_lost", "tasks.claim")
        self.assertEqual(await self.claim(0), task)
        await self.stop_server()
        await self.start_server()
        await self.open_clients()
        self.assert_tool_error(await self.call(0, "knowledge.upsert", edit), "revision_required", "knowledge.read")
        self.data(await self.call(0, "knowledge.upsert", {**edit, "revision": row["revision"]}))

    @with_clients
    async def test_idle_and_repeat_claim_skip_baseline(self):
        self.review_project()
        with patch.object(forest_knowledge, "review_baseline", wraps=forest_knowledge.review_baseline) as scan:
            self.assertIsNone(await self.claim(0))
            scan.assert_not_called()
            task = await self.add_task("调整订单")
            self.assertEqual(await self.claim(0), task)
            self.assertEqual(await self.claim(0), task)
            self.assertIsNone(await self.claim(1))
            self.clock.value += 31
            self.assertEqual(await self.claim(1), task)
            # The new executor takes a fresh baseline after the lease expires.
            self.assertEqual(scan.call_count, 2)

    @with_clients
    async def test_claim_rechecks_ownership_after_unlocked_scan(self):
        self.review_project()
        task = await self.add_task("检查订单")
        db = Coordinator(self.database, lease_seconds=30, clock=self.clock)
        scan = forest_knowledge.review_baseline

        def compete(root):
            self.assertEqual(db.claim(self.project, task, "B", "session-b"), task)
            return scan(root)

        with patch.object(forest_knowledge, "review_baseline", compete):
            self.assertIsNone(await self.claim(0))
        self.assertEqual(await self.claim(1), task)

    @with_clients
    async def test_lease_transfer_while_waiting_for_knowledge_lock(self):
        self.review_project()
        record = {"project_root": self.project, "kind": "spec", "title": "订单重试", "content": "一次"}
        row = self.data(await self.call(0, "knowledge.upsert", record))["report"]
        task = await self.add_task("调整订单重试")
        await self.claim(0)
        scope = {"session_id": "session-a", "task_id": task}
        self.data(await self.call(0, "knowledge.read", {
            "project_root": self.project, **scope, "task": "订单重试",
        }))
        lock = forest_knowledge.file_lock
        db = Coordinator(self.database, lease_seconds=30, clock=self.clock)

        @contextmanager
        def transfer(path):
            with lock(path):
                self.clock.value += 31
                self.assertEqual(db.claim(self.project, task, "B", "session-a"), task)
                yield

        with patch.object(forest_knowledge, "file_lock", transfer):
            result = await self.call(0, "knowledge.upsert", {
                **scope, **record, "agent": "A", "entry_id": row["id"], "content": "两次",
            })
        self.assert_tool_error(result, "lease_lost", "tasks.claim")
        self.assertEqual(forest_knowledge.read(Path(self.project), row["id"])["content"], "一次")

    @with_clients
    async def test_reclaim_by_same_executor_while_waiting_for_knowledge_lock(self):
        self.review_project()
        record = {"project_root": self.project, "kind": "spec", "title": "订单重试", "content": "一次"}
        row = self.data(await self.call(0, "knowledge.upsert", record))["report"]
        task = await self.add_task("调整订单重试")
        await self.claim(0)
        scope = {"session_id": "session-a", "task_id": task}
        self.data(await self.call(0, "knowledge.read", {
            "project_root": self.project, **scope, "task": "订单重试",
        }))
        lock = forest_knowledge.file_lock
        db = Coordinator(self.database, lease_seconds=30, clock=self.clock)

        @contextmanager
        def reclaim(path):
            with lock(path):
                self.clock.value += 31
                self.assertEqual(db.claim(self.project, task, "A", "session-a"), task)
                yield

        with patch.object(forest_knowledge, "file_lock", reclaim):
            result = await self.call(0, "knowledge.upsert", {
                **scope, **record, "agent": "A", "entry_id": row["id"], "content": "两次",
            })
        self.assert_tool_error(result, "revision_required", "认领已变化")
        self.assertEqual(forest_knowledge.read(Path(self.project), row["id"])["content"], "一次")

    @with_clients
    async def test_accept_normalizes_empty_revision_before_knowledge_gate(self):
        self.review_project()
        self.data(await self.call(0, "knowledge.upsert", {
            "project_root": self.project, "kind": "spec", "title": "订单重试", "content": "仅一次",
            "related_paths": ["order.py"],
        }))
        session = {"session_id": "session-a", "project_root": self.project}
        self.data(await self.call(0, "requirements.upsert", {**session, "text": "运行回归"}))
        task = await self.add_task("修改订单重试")
        await self.claim(0)
        completed = await self.finish_review_task(task, changed_paths=["order.py"])
        self.assertIn("knowledge_review", completed)
        accept = {"project": self.project, "task_ids": [task], "evidence": "确认", **session}
        for revision in ("", "   "):
            with self.subTest(revision=revision):
                self.assert_tool_error(await self.call(0, "tasks.accept", {
                    **accept, "revision": revision, "requirement_results": [],
                }), "revision_required", "workflow.bootstrap_readonly")

    @with_clients
    async def test_empty_revision_cannot_accept_on_fresh_session(self):
        self.review_project()
        task = await self.add_task("新增订单架构决策")
        await self.claim(0)
        await self.finish_review_task(task)
        session = {"session_id": "session-a", "project_root": self.project}
        self.assert_tool_error(await self.call(0, "tasks.accept", {
            "project": self.project, "task_ids": [task], "evidence": "确认",
            **session, "revision": "", "requirement_results": [],
        }), "revision_required", "workflow.bootstrap_readonly")
        self.assert_tool_error(await self.call(0, "workflow.checkpoint", {
            "project": self.project, **session, "revision": "   ", "task_ids": [task],
            "user_evidence": "确认", "requirement_results": [],
        }), "revision_required", "workflow.bootstrap_readonly")
        status = self.data(await self.call(0, "workflow.checkpoint", {
            "project": self.project, "session_id": "session-a", "revision": "   ", "knowledge_offset": 1,
        }))
        self.assertIsNone(status["requirements_passed"])

    @with_clients
    async def test_delivery_reports_knowledge_invalid_while_forest_broken(self):
        root = self.review_project()
        task = await self.add_task("新增订单架构决策")
        await self.claim(0)
        self.assertIn("knowledge_review", await self.finish_review_task(task))
        broken = root / ".doc-forest/.doc-forest/broken.md"
        broken.parent.mkdir(parents=True)
        broken.write_text("invalid")
        self.assert_tool_error(await self.call(0, "workflow.checkpoint", {
            "project": self.project, "session_id": "session-a", "project_root": self.project,
            "requirement_results": [],
        }), "knowledge_invalid", "forest.validate")

    @with_clients
    async def test_unmet_review_reports_remaining_knowledge_hints(self):
        self.review_project()
        task = await self.add_task("新增订单架构决策")
        await self.claim(0)
        self.assertIn("knowledge_review", await self.finish_review_task(task))
        scope = {"project_root": self.project, "session_id": "session-a"}
        requirement = self.data(await self.call(0, "requirements.upsert", {
            **scope, "text": "验证存储",
        }))["result"]["id"]
        rev = self.data(await self.call(0, "requirements.list", scope))["revision"]
        result = self.data(await self.call(0, "workflow.checkpoint", {
            **scope, "project": self.project, "revision": rev, "task_ids": [task],
            "requirement_results": [{"requirement_id": requirement, "status": "unmet",
                                     "evidence": "未验证", "reason": "环境不可用"}],
        }))
        self.assertFalse(result["requirements_passed"])
        self.assertIn(task, result["knowledge_review"])

    @with_clients
    async def test_delivery_holds_knowledge_write_lock_until_resolution_commit(self):
        self.review_project()
        task = await self.add_task("新增订单架构决策")
        await self.claim(0)
        await self.finish_review_task(task)
        self.data(await self.call(0, "knowledge.upsert", {
            "project_root": self.project, "title": "订单存储", "kind": "adr", "content": "按日期分表",
        }))
        expected = self.database.parent / "knowledge" / hashlib.sha256(self.project.encode()).hexdigest()
        events = []
        outstanding = forest_knowledge.outstanding
        resolve = Coordinator.knowledge_review

        @contextmanager
        def trace_lock(path):
            with forest_knowledge.file_lock(path):
                if path == expected:
                    events.append("lock")
                yield
                if path == expected:
                    events.append("unlock")

        def check(*args):
            events.append("check")
            return outstanding(*args)

        @contextmanager
        def commit(*args):
            with resolve(*args):
                yield
            with sqlite3.connect(self.database) as connection:
                self.assertIsNone(connection.execute(
                    "SELECT knowledge_state FROM tasks WHERE id=?", (task,)).fetchone()[0])
            events.append("commit")

        with patch("coordination.mcp_server.file_lock", trace_lock), patch.object(
            forest_knowledge, "outstanding", check
        ), patch.object(Coordinator, "knowledge_review", commit):
            args = {"project": self.project, "project_root": self.project, "session_id": "session-a",
                    "requirement_results": []}
            self.assertTrue(self.data(await self.call(0, "workflow.checkpoint", args))["requirements_passed"])
        self.assertEqual(events, ["lock", "check", "commit", "unlock"])

    @with_clients
    async def test_delivery_detects_document_revert_after_completion(self):
        root = self.review_project()
        record = {"project_root": self.project, "kind": "scenario", "title": "订单重试",
                  "content": "一次", "related_paths": ["order.py"]}
        old = self.data(await self.call(0, "knowledge.upsert", record))["report"]
        task = await self.add_task("修改订单重试")
        await self.claim(0)
        (root / "order.py").write_text("changed")
        edit = {**record, "entry_id": old["id"], "revision": old["revision"], "content": "两次"}
        new = self.data(await self.call(0, "knowledge.upsert", edit))["report"]
        self.assertEqual(await self.finish_review_task(task), {"ok": True})
        self.data(await self.call(0, "knowledge.upsert", {
            **edit, "revision": new["revision"], "content": "一次",
        }))
        args = {"project": self.project, "project_root": self.project, "session_id": "session-a",
                "requirement_results": []}
        self.assert_tool_error(await self.call(0, "workflow.checkpoint", args),
                               "knowledge_review_required", old["id"])
        self.data(await self.call(0, "knowledge.upsert", edit))
        self.assertTrue(self.data(await self.call(0, "workflow.checkpoint", args))["requirements_passed"])

    @with_clients
    async def test_unmet_delivery_commits_resolved_knowledge(self):
        root = self.review_project()
        task = await self.add_task("新增订单架构决策")
        await self.claim(0)
        await self.finish_review_task(task)
        scope = {"project_root": self.project, "session_id": "session-a"}
        doc = self.data(await self.call(0, "knowledge.upsert", {
            "project_root": self.project, "kind": "adr", "title": "订单存储", "content": "采用事件流",
        }))["report"]
        requirement = self.data(await self.call(0, "requirements.upsert", {
            **scope, "text": "验证存储",
        }))["result"]["id"]
        rev = self.data(await self.call(0, "requirements.list", scope))["revision"]
        result = self.data(await self.call(0, "workflow.checkpoint", {
            **scope, "project": self.project, "revision": rev,
            "requirement_results": [{"requirement_id": requirement, "status": "unmet",
                                     "evidence": "未验证", "reason": "环境不可用"}],
        }))
        self.assertFalse(result["requirements_passed"])
        status = self.data(await self.call(0, "workflow.checkpoint", {
            "project": self.project, "session_id": "session-a",
        }))
        self.assertNotIn("knowledge_review", status)
        self.assertIn("knowledge_reviewed", str(Coordinator(self.database).events(self.project)))
        (root / doc["path"]).unlink()

    @with_clients
    async def test_unmet_review_accepts_cross_session_knowledge_reasons(self):
        self.review_project()
        task = await self.add_task("新增订单架构决策")
        await self.claim(0)
        self.assertIn("knowledge_review", await self.finish_review_task(task))
        scope = {"project_root": self.project, "session_id": "session-b"}
        requirement = self.data(await self.call(1, "requirements.upsert", {
            **scope, "text": "验证存储",
        }))["result"]["id"]
        rev = self.data(await self.call(1, "requirements.list", scope))["revision"]
        result = self.data(await self.call(1, "workflow.checkpoint", {
            "project": self.project, **scope, "revision": rev, "task_ids": [task],
            "requirement_results": [{"requirement_id": requirement, "status": "unmet",
                                     "evidence": "未验证", "reason": "环境不可用"}],
            "knowledge_unchanged": {task: {"adr": "暂不记录"}},
        }))
        self.assertFalse(result["requirements_passed"])
        self.assertNotIn("knowledge_review", result)
        status = self.data(await self.call(0, "workflow.checkpoint", {
            "project": self.project, "session_id": "session-a",
        }))
        self.assertNotIn("knowledge_review", status)

    @with_clients
    async def test_review_separates_decisions_and_reasons(self):
        self.review_project()
        task = await self.add_task("新增订单架构决策；新增库存架构决策")
        await self.claim(0)
        items = (await self.finish_review_task(task))["knowledge_review"][task]["items"]
        self.assertEqual(len(items), 2)
        self.data(await self.call(0, "knowledge.upsert", {
            "project_root": self.project, "kind": "adr", "title": "订单存储", "content": "采用事件流",
        }))
        args = {"project": self.project, "project_root": self.project, "session_id": "session-a",
                "requirement_results": []}
        self.assert_tool_error(await self.call(0, "workflow.checkpoint", args),
                               "knowledge_review_required", "库存")
        remaining = self.data(await self.call(0, "workflow.checkpoint", {
            "project": self.project, "session_id": "session-a",
        }))["knowledge_review"][task]["items"]
        self.assertEqual(remaining, items[1:])
        self.assertTrue(self.data(await self.call(0, "workflow.checkpoint", {
            **args, "knowledge_unchanged": {task: {remaining[0]["key"]: "库存决策仍在讨论"}},
        }))["requirements_passed"])

    @with_clients
    async def test_knowledge_review_lifecycle(self):
        root = self.review_project()
        session = {"project": self.project, "session_id": "session-a"}
        delivery = {**session, "project_root": self.project, "requirement_results": []}
        record = {"project_root": self.project, "kind": "scenario", "title": "订单重试",
                  "content": "仅重试一次", "related_paths": ["order.py"]}
        row = self.data(await self.call(0, "knowledge.upsert", record))["report"]
        task = await self.add_task("修复订单重试")
        self.assertEqual(task, await self.claim(0))
        (root / "order.py").write_text("after")
        self.assertEqual(task, await self.claim(0))
        done = await self.finish_review_task(task)
        self.assertTrue(done["ok"])
        self.assertIn(row["id"], str(done["knowledge_review"]))
        self.assertNotIn("仅重试一次", str(done))
        other = self.data(await self.call(1, "workflow.checkpoint", {**session, "session_id": "session-b"}))
        self.assertNotIn("knowledge_review", other)
        self.assert_tool_error(await self.call(0, "workflow.checkpoint", delivery),
                               "knowledge_review_required", row["id"])
        self.data(await self.call(0, "knowledge.upsert", {
            **record, "entry_id": row["id"], "revision": row["revision"], "content": "重试两次",
        }))
        result = self.data(await self.call(0, "workflow.checkpoint", delivery))
        self.assertTrue(result["requirements_passed"])
        self.assertNotIn("knowledge_review", result)
        self.assertNotIn("knowledge_review", self.data(await self.call(0, "workflow.checkpoint", session)))

    @with_clients
    async def test_knowledge_review_reason_and_quiet_paths(self):
        root = self.review_project()
        mirror = root / ".doc-forest"
        offline = mirror.rename(self.base / "offline")
        session = {"project": self.project, "session_id": "session-a"}
        for title in ("检查架构决策", "修复错别字", "新增架构决策"):
            task = await self.add_task(title)
            self.assertEqual(task, await self.claim(0))
            done = await self.finish_review_task(task)
            if title == "新增架构决策":
                self.assertIn("adr", str(done["knowledge_review"]))
            else:
                self.assertEqual(done, {"ok": True})
        delivery = {**session, "project_root": self.project, "requirement_results": []}
        reason = "仅整理讨论记录，尚未批准方案"
        self.assertFalse(mirror.exists())
        self.assert_tool_error(await self.call(0, "workflow.checkpoint", {
            **delivery, "knowledge_unchanged": {task: {"adr": reason}},
        }), "forest_invalid", "missing_directory")
        self.assertFalse(mirror.exists())
        offline.rename(mirror)
        self.assertTrue(self.data(await self.call(0, "workflow.checkpoint", {
            **delivery, "knowledge_unchanged": {task: {"adr": reason}},
        }))["requirements_passed"])
        self.assertNotIn("knowledge_review", self.data(await self.call(0, "workflow.checkpoint", session)))
        self.assertIn(reason, str(Coordinator(self.database).events(self.project)))
        self.assertFalse((root / ".doc-forest/.doc-forest").exists())

    @with_clients
    async def test_review_survives_restart_and_gates_cross_session_acceptance(self):
        self.review_project()
        task = await self.add_task("新增订单架构决策")
        self.assertEqual(task, await self.claim(0))
        await self.finish_review_task(task)
        await self.stop_server()
        await self.start_server()
        await self.open_clients()
        session = {"session_id": "session-b", "project_root": self.project}
        rev = self.data(await self.call(1, "requirements.list", session))["revision"]
        args = {**session, "task_ids": [task], "project": self.project, "revision": rev,
                "requirement_results": []}
        record = {"project_root": self.project, "kind": "adr", "title": "报表", "content": "使用离线汇总"}
        self.data(await self.call(1, "knowledge.upsert", record))
        self.assert_tool_error(await self.call(1, "tasks.accept", {**args, "evidence": "确认"}),
                               "knowledge_review_required", task)
        self.assert_tool_error(await self.call(1, "workflow.checkpoint", {
            **args, "user_evidence": "确认", "knowledge_unchanged": {task: {"adr": "  "}},
        }), "knowledge_reason_invalid", "'adr'")
        self.data(await self.call(1, "knowledge.upsert", {**record, "title": "订单存储"}))
        result = self.data(await self.call(1, "workflow.checkpoint", {**args, "user_evidence": "确认"}))
        self.assertEqual(result["cleaned"], [task])

    @with_clients
    async def test_review_scope_supersession_and_revisions(self):
        root = self.review_project()
        session = {"project": self.project, "session_id": "session-a"}
        record = {"project_root": self.project, "kind": "adr", "title": "目录约束",
                  "content": "按目录存放", "related_paths": ["src"]}
        old = self.data(await self.call(0, "knowledge.upsert", record))["report"]
        other = self.data(await self.call(0, "knowledge.upsert", {
            **record, "kind": "spec", "title": "其他", "related_paths": ["order.py"],
        }))["report"]
        task = await self.add_task("迁移模块并修改目录约束")
        self.assertEqual(task, self.data(await self.call(0, "tasks.claim", {
            **session, "task_id": task, "agent": "A",
        }))["task_id"])
        (root / "order.py").write_text("concurrent edit")
        done = await self.finish_review_task(task, changed_paths=["src/sub/module.py"])
        self.assertIn(old["id"], str(done))
        self.assertNotIn(other["id"], str(done))
        self.data(await self.call(0, "knowledge.upsert", {
            **record, "supersedes": old["id"], "content": "改为按模块存放",
        }))
        self.assertNotIn("knowledge_review", self.data(await self.call(0, "workflow.checkpoint", session)))
        task = await self.add_task("调整目录约束")
        await self.claim(0)
        self.data(await self.call(0, "knowledge.upsert", {
            **record, "kind": "spec", "title": "其他", "related_paths": ["order.py"],
            "entry_id": other["id"], "revision": other["revision"], "content": "新规则",
        }))
        self.assertEqual(await self.finish_review_task(task, changed_paths=["order.py"]), {"ok": True})

    @with_clients
    async def test_review_paging_and_invalid_evidence(self):
        self.review_project()
        session = {"project": self.project, "session_id": "session-a"}
        for i in range(4):
            self.data(await self.call(0, "knowledge.upsert", {
                "project_root": self.project, "kind": "spec", "title": f"规格 {i}",
                "content": "不自动返回正文", "related_paths": ["order.py"],
            }))
        task = await self.add_task("调整规格 0、规格 1、规格 2、规格 3")
        await self.claim(0)
        first = (await self.finish_review_task(task, changed_paths=["order.py"]))["knowledge_review"][task]
        self.assertEqual(len(first["items"]), 3)
        self.assertNotIn("不自动返回正文", str(first))
        second = self.data(await self.call(0, "workflow.checkpoint", {
            **session, "knowledge_offset": first["next_offset"],
        }))["knowledge_review"][task]
        reasons = {item["id"]: "仅调整实现" for item in first["items"]}
        last = second["items"][0]["id"]
        self.assertNotIn(last, reasons)
        delivery = {**session, "project_root": self.project, "requirement_results": []}
        self.assert_tool_error(await self.call(0, "workflow.checkpoint", {
            **delivery, "knowledge_unchanged": {task: reasons},
        }), "knowledge_review_required", last)
        self.assert_tool_error(await self.call(0, "workflow.checkpoint", {
            **delivery, "knowledge_unchanged": {task: {"unknown": "无变化"}},
        }), "knowledge_reason_invalid", "ID")
        reasons[last] = "第四项无需修改"
        self.assert_tool_error(await self.call(0, "workflow.checkpoint", {
            **session, "project_root": self.project, "requirement_results": [], "revision": "wrong",
            "knowledge_unchanged": {task: reasons},
        }), "revision_mismatch", "requirements.list_readonly")
        status = self.data(await self.call(0, "workflow.checkpoint", session))
        self.assertEqual(status["knowledge_review"][task], first)
        self.assertNotIn("knowledge_state", status["tasks"][0])
        rev = self.data(await self.call(0, "requirements.list", {
            "project_root": self.project, "session_id": "session-a",
        }))["revision"]
        self.assertTrue(self.data(await self.call(0, "workflow.checkpoint", {
            **delivery, "revision": rev, "knowledge_unchanged": {task: reasons},
        }))["requirements_passed"])
        self.assertIn(last, str(Coordinator(self.database).events(self.project)))

    @with_clients
    async def test_review_paging_stays_stable_after_updates(self):
        self.review_project()
        session = {"project": self.project, "session_id": "session-a"}
        rows = {}
        for i in range(4):
            rows[f"规格 {i}"] = self.data(await self.call(0, "knowledge.upsert", {
                "project_root": self.project, "kind": "spec", "title": f"规格 {i}",
                "content": "不自动返回正文", "related_paths": ["order.py"],
            }))["report"]
        task = await self.add_task("调整规格 0、规格 1、规格 2、规格 3")
        await self.claim(0)
        first = (await self.finish_review_task(task, changed_paths=["order.py"]))["knowledge_review"][task]
        shown = [item["id"] for item in first["items"]]
        self.assertEqual(len(shown), 3)
        remaining = [row["id"] for row in rows.values() if row["id"] not in shown]
        title, done = next((title, row) for title, row in rows.items() if row["id"] == shown[0])
        self.data(await self.call(0, "knowledge.upsert", {
            "project_root": self.project, "kind": "spec", "title": title, "content": "新规则",
            "related_paths": ["order.py"], "entry_id": done["id"], "revision": done["revision"],
        }))
        second = self.data(await self.call(0, "workflow.checkpoint", {
            **session, "knowledge_offset": first["next_offset"],
        }))["knowledge_review"][task]
        self.assertEqual([item["id"] for item in second["items"]], remaining)
        beyond = self.data(await self.call(0, "workflow.checkpoint", {
            **session, "knowledge_offset": 50,
        }))["knowledge_review"][task]
        self.assertEqual({item["id"] for item in beyond["items"]},
                         {row["id"] for row in rows.values()} - {done["id"]})

    @with_clients
    async def test_review_paging_restarts_when_offset_tail_is_resolved(self):
        self.review_project()
        session = {"project": self.project, "session_id": "session-a"}
        rows = {}
        for i in range(4):
            rows[f"规格 {i}"] = self.data(await self.call(0, "knowledge.upsert", {
                "project_root": self.project, "kind": "spec", "title": f"规格 {i}",
                "content": "不自动返回正文", "related_paths": ["order.py"],
            }))["report"]
        task = await self.add_task("调整规格 0、规格 1、规格 2、规格 3")
        await self.claim(0)
        first = (await self.finish_review_task(task, changed_paths=["order.py"]))["knowledge_review"][task]
        shown = {item["id"] for item in first["items"]}
        self.assertEqual(len(shown), 3)
        title, tail = next((title, row) for title, row in rows.items() if row["id"] not in shown)
        self.data(await self.call(0, "knowledge.upsert", {
            "project_root": self.project, "kind": "spec", "title": title, "content": "新规则",
            "related_paths": ["order.py"], "entry_id": tail["id"], "revision": tail["revision"],
        }))
        restarted = self.data(await self.call(0, "workflow.checkpoint", {
            **session, "knowledge_offset": first["next_offset"],
        }))["knowledge_review"][task]
        self.assertEqual({item["id"] for item in restarted["items"]}, shown)

    @with_clients
    async def test_checkpoint_validates_knowledge_paging_arguments(self):
        self.review_project()
        session = {"project": self.project, "session_id": "session-a"}
        delivery = {"project_root": self.project, "requirement_results": []}
        for extra in ({"knowledge_offset": 1}, {"knowledge_offsets": {"TASK-001": 1}}):
            with self.subTest(extra=extra):
                self.assert_tool_error(await self.call(0, "workflow.checkpoint", {
                    **session, **delivery, **extra,
                }), "knowledge_offset_invalid", "仅状态检查")
        for extra in ({"knowledge_offset": -1}, {"knowledge_offsets": {"TASK-001": -1}}):
            with self.subTest(extra=extra):
                self.assert_tool_error(await self.call(0, "workflow.checkpoint", {
                    **session, **extra,
                }), "knowledge_offset_invalid", "非负")
                self.assert_tool_error(await self.call(0, "workflow.checkpoint", {
                    **session, **delivery, **extra,
                }), "knowledge_offset_invalid", "非负")
        self.assertTrue(self.data(await self.call(0, "workflow.checkpoint", {
            **session, **delivery, "knowledge_offsets": {"TASK-001": 0},
        }))["requirements_passed"])
        self.data(await self.call(0, "workflow.checkpoint", session))

    @with_clients
    async def test_complete_and_checkpoint_paging_use_same_slots(self):
        self.review_project()
        session = {"project": self.project, "session_id": "session-a"}
        rows = {}
        for i in range(6):
            rows[f"规格 {i}"] = self.data(await self.call(0, "knowledge.upsert", {
                "project_root": self.project, "kind": "spec", "title": f"规格 {i}",
                "content": "不自动返回正文", "related_paths": ["order.py"],
            }))["report"]
        task = await self.add_task("调整规格 0、规格 1、规格 2、规格 3、规格 4、规格 5")
        await self.claim(0)
        title, done = min(rows.items(), key=lambda pair: pair[1]["id"])
        self.data(await self.call(0, "knowledge.upsert", {
            "project_root": self.project, "kind": "spec", "title": title, "content": "新规则",
            "related_paths": ["order.py"], "entry_id": done["id"], "revision": done["revision"],
        }))
        page1 = (await self.finish_review_task(task, changed_paths=["order.py"]))["knowledge_review"][task]
        shown = [item["id"] for item in page1["items"]]
        page2 = self.data(await self.call(0, "workflow.checkpoint", {
            **session, "knowledge_offset": page1["next_offset"],
        }))["knowledge_review"][task]
        second = [item["id"] for item in page2["items"]]
        self.assertFalse(set(shown) & set(second))
        expected = {row["id"] for row in rows.values()} - {done["id"]}
        self.assertEqual(set(shown) | set(second), expected)

    @with_clients
    async def test_multiple_tasks_page_with_individual_offsets(self):
        self.review_project()
        session = {"project": self.project, "session_id": "session-a"}
        rows = {}
        for group in ("甲规格", "乙规格"):
            for i in range(5 if group == "甲规格" else 6):
                title = f"{group} {i}"
                rows[title] = self.data(await self.call(0, "knowledge.upsert", {
                    "project_root": self.project, "kind": "spec", "title": title,
                    "content": "不自动返回正文", "related_paths": ["order.py"],
                }))["report"]
        first = await self.add_task("调整" + "、".join(f"甲规格 {i}" for i in range(5)))
        second = await self.add_task("调整" + "、".join(f"乙规格 {i}" for i in range(6)))
        self.assertEqual(first, await self.claim(0))
        hints = (await self.finish_review_task(first, changed_paths=["order.py"]))["knowledge_review"]
        self.assertEqual(hints[first]["next_offset"], 3)
        self.assertEqual(second, await self.claim(0))
        second_rows = {title: row for title, row in rows.items() if title.startswith("乙规格")}
        updated = sorted(second_rows.items(), key=lambda pair: pair[1]["id"])[:2]
        for title, row in updated:
            self.data(await self.call(0, "knowledge.upsert", {
                "project_root": self.project, "kind": "spec", "title": title, "content": "新规则",
                "related_paths": ["order.py"], "entry_id": row["id"], "revision": row["revision"],
            }))
        hints.update((await self.finish_review_task(second, changed_paths=["order.py"]))["knowledge_review"])
        offsets = {task: hint["next_offset"] for task, hint in hints.items()}
        self.assertNotEqual(offsets[first], offsets[second])
        shown = {task: {item["id"] for item in hint["items"]} for task, hint in hints.items()}
        page = self.data(await self.call(0, "workflow.checkpoint", {
            **session, "knowledge_offsets": offsets,
        }))["knowledge_review"]
        expected = {
            first: {row["id"] for title, row in rows.items() if title.startswith("甲规格")},
            second: {row["id"] for title, row in second_rows.items()} - {row["id"] for _, row in updated},
        }
        for task in (first, second):
            rest = {item["id"] for item in page[task]["items"]}
            self.assertFalse(shown[task] & rest)
            self.assertEqual(shown[task] | rest, expected[task])
        fallback = self.data(await self.call(0, "workflow.checkpoint", {
            **session, "knowledge_offsets": {first: offsets[first]},
        }))["knowledge_review"]
        self.assertEqual({item["id"] for item in fallback[first]["items"]}, expected[first] - shown[first])
        self.assertEqual({item["id"] for item in fallback[second]["items"]}, shown[second])

    @with_clients
    async def test_review_nested_sources_only_related_and_explicit_scope(self):
        root = self.review_project()
        file = root / "src/lib/cache.py"
        file.parent.mkdir(parents=True)
        file.write_text("v1")
        for title in ("缓存过期", "日志格式", "图片尺寸", "导出历史"):
            self.data(await self.call(0, "knowledge.upsert", {
                "project_root": self.project, "kind": "spec", "title": title,
                "content": "默认 10 天", "related_paths": ["src"],
            }))
        task = await self.add_task("缓存过期")
        await self.claim(0)
        file.write_text("v2 edited")
        result = await self.finish_review_task(task)
        self.assertEqual([r["title"] for r in result["knowledge_review"][task]["items"]], ["缓存过期"])
        for title, paths in [("修复缓存过期", ["other.py"]), ("实现已记录的规则", None)]:
            task = await self.add_task(title)
            await self.claim(0)
            file.write_text(title)
            self.assertNotIn("knowledge_review", await self.finish_review_task(task, changed_paths=paths))

    @with_clients
    async def test_review_new_policy_from_acceptance_and_verification(self):
        self.review_project()
        for title, criteria, verification in [
            ("调整事件保留期限", "功能通过", "完成"),
            ("存储清理", "备份从 7 天改为 30 天", "完成"),
            ("恢复配置", "功能通过", "默认重试次数由 3 调整为 5"),
        ]:
            task = self.data(await self.call(0, "tasks.add", {
                "project": self.project, "title": title, "acceptance_criteria": [criteria],
            }))["task_id"]
            await self.claim(0)
            result = await self.finish_review_task(task, verification=verification)
            self.assertEqual(result["knowledge_review"][task]["items"], [{"kind": "spec"}])

    @with_clients
    async def test_broken_knowledge_can_be_claimed_for_repair(self):
        root = self.review_project()
        broken = root / ".doc-forest/.doc-forest/broken.md"
        broken.parent.mkdir(parents=True)
        broken.write_text("invalid")
        task = await self.add_task("修复损坏的文档")
        params = {"project": self.project, "task_id": task, "session_id": "session-a", "agent": "A"}
        claim = self.data(await self.call(0, "tasks.claim", params))
        self.assertEqual(claim["task_id"], task)
        self.assertIn("forest.validate", claim["warning"])
        done = self.data(await self.call(0, "tasks.complete", {**params, "verification": "验证"}))
        self.assertTrue(done["ok"])
        self.assertIn("knowledge_invalid", done["warning"])

    @with_clients
    async def test_invalid_forest_config_defers_review_with_warning(self):
        root = self.review_project()
        (root / ".doc-forest.yml").write_text("schema_version: [broken\n")
        task = await self.add_task("新增订单架构决策")
        params = {"project": self.project, "task_id": task, "session_id": "session-a", "agent": "A"}
        claim = self.data(await self.call(0, "tasks.claim", params))
        self.assertEqual(claim["task_id"], task)
        self.assertIn("knowledge_invalid", claim["warning"])
        self.assertIn("forest.validate", claim["warning"])
        done = self.data(await self.call(0, "tasks.complete", {**params, "verification": "验证"}))
        self.assertTrue(done["ok"])
        self.assertIn("knowledge_invalid", done["warning"])
        self.assert_tool_error(await self.call(0, "workflow.checkpoint", {
            "project": self.project, "session_id": "session-a", "project_root": self.project,
            "requirement_results": [],
        }), "knowledge_invalid", "forest.validate")

    @with_clients
    async def test_read_only_observation_protects_existing_mirror_without_disk_marker(self):
        root = self.review_project()
        forest_knowledge.upsert(root, self.base / "external", "scenario", "订单重试", "一次")
        args = {"project_root": self.project}
        read = self.data(await self.call(0, "knowledge.read", {**args, "task": "订单重试"}))
        self.assertIn("订单重试", str(read))
        self.assertFalse((self.database.parent / "knowledge").exists())
        mirror = root / ".doc-forest"
        mirror.rename(self.base / "offline")
        self.assert_tool_error(await self.call(0, "knowledge.upsert", {
            **args, "kind": "scenario", "title": "新条目", "content": "二次",
        }), "knowledge_invalid", ".doc-forest")
        self.assertFalse(mirror.exists())

    @with_clients
    async def test_missing_mirror_does_not_establish_empty_claim_baseline(self):
        root = self.review_project()
        self.data(await self.call(0, "knowledge.upsert", {
            "project_root": self.project, "kind": "scenario", "title": "订单重试",
            "content": "一次", "related_paths": ["order.py"],
        }))
        mirror = root / ".doc-forest"
        moved = mirror.rename(self.base / "offline")
        await self.stop_server()
        await self.start_server()
        await self.open_clients()
        self.assert_tool_error(await self.call(0, "knowledge.upsert", {
            "project_root": self.project, "kind": "scenario", "title": "新条目", "content": "二次",
        }), "knowledge_invalid", ".doc-forest")
        self.assertFalse(mirror.exists())
        self.assert_tool_error(await self.call(0, "knowledge.read", {
            "project_root": self.project, "task": "订单重试",
        }), "knowledge_invalid", ".doc-forest")
        report = self.data(await self.call(0, "forest.locate_readonly", {
            "project_root": self.project, "task": "订单重试",
        }))["report"]
        self.assertIn("knowledge_error", report)
        claimed = self.data(await self.call(0, "tasks.add", {
            "project": self.project, "title": "修改订单重试", "acceptance_criteria": ["验证"],
            "agent": "A", "session_id": "session-a",
        }))
        self.assertIn("knowledge_invalid", claimed.get("warning", ""))
        moved.rename(mirror)
        (root / "order.py").write_text("changed")
        done = await self.finish_review_task(claimed["task_id"], changed_paths=["order.py"])
        self.assertIn("knowledge_review", done)
        mirror.rename(moved)
        args = {"project": self.project, "session_id": "session-a"}
        status = self.data(await self.call(0, "workflow.checkpoint", args))
        self.assertIn("knowledge_invalid", status.get("warning", ""))
        moved.rename(mirror)
        restored = self.data(await self.call(0, "workflow.checkpoint", args))
        self.assertEqual(restored["knowledge_review"], done["knowledge_review"])

    @with_clients
    async def test_config_directory_defers_review_until_repaired(self):
        root = self.review_project()
        config = root / ".doc-forest.yml"
        saved = config.rename(root / "saved.yml")
        config.mkdir()
        task = await self.add_task("新增订单架构决策")
        claimed = self.data(await self.call(0, "tasks.claim", {
            "project": self.project, "task_id": task, "session_id": "session-a", "agent": "A",
        }))
        self.assertIn("knowledge_invalid", claimed.get("warning", ""))
        done = await self.finish_review_task(task)
        self.assertIn("knowledge_invalid", done.get("warning", ""))
        self.assert_tool_error(await self.call(0, "forest.validate", {"project_root": self.project}),
                               "forest_config_invalid", ".doc-forest.yml")
        args = {"project": self.project, "session_id": "session-a"}
        self.assert_tool_error(await self.call(0, "workflow.checkpoint", {
            **args, "project_root": self.project, "requirement_results": [],
        }), "knowledge_invalid", "forest.validate")
        config.rmdir()
        saved.rename(config)
        status = self.data(await self.call(0, "workflow.checkpoint", args))
        self.assertIn(task, status["knowledge_review"])

    @with_clients
    async def test_unavailable_project_does_not_disable_forest(self):
        root = self.review_project()
        self.data(await self.call(0, "knowledge.upsert", {
            "project_root": self.project, "kind": "scenario", "title": "订单重试",
            "content": "一次", "related_paths": ["order.py"],
        }))
        task = await self.add_task("修改订单重试")
        await self.claim(0)
        moved = root.rename(self.base / "offline")
        done = await self.finish_review_task(task, changed_paths=["order.py"])
        self.assertIn("knowledge_invalid", done.get("warning", ""))
        args = {"project": self.project, "session_id": "session-a"}
        status = self.data(await self.call(0, "workflow.checkpoint", args))
        self.assertIn("knowledge_invalid", status.get("warning", ""))
        moved.rename(root)
        status = self.data(await self.call(0, "workflow.checkpoint", args))
        self.assertIn(task, status["knowledge_review"])

    @with_clients
    async def test_offline_completion_scans_once_on_recovery(self):
        root = self.review_project()
        self.data(await self.call(0, "knowledge.upsert", {
            "project_root": self.project, "kind": "scenario", "title": "订单重试",
            "content": "一次", "related_paths": ["order.py"],
        }))
        args = {"project": self.project, "session_id": "session-a"}
        for changed in (False, True):
            task = await self.add_task("检查订单重试")
            await self.claim(0)
            if changed:
                (root / "order.py").write_text("actual change")
            moved = root.rename(self.base / "offline")
            done = await self.finish_review_task(task)
            self.assertIn("knowledge_invalid", done.get("warning", ""))
            moved.rename(root)
            status = self.data(await self.call(0, "workflow.checkpoint", args))
            self.assertEqual(task in status.get("knowledge_review", {}), changed)
            self.assertIn("knowledge_scan_partial", status.get("warning", ""))
            (root / "order.py").write_text("later")
            again = self.data(await self.call(0, "workflow.checkpoint", args))
            self.assertEqual(again.get("knowledge_review"), status.get("knowledge_review"))

    @with_clients
    async def test_dangling_config_link_preserves_pending_review(self):
        root = self.review_project()
        self.data(await self.call(0, "knowledge.upsert", {
            "project_root": self.project, "kind": "scenario", "title": "订单重试",
            "content": "一次", "related_paths": ["order.py"],
        }))
        task = await self.add_task("修改订单重试")
        await self.claim(0)
        done = await self.finish_review_task(task, changed_paths=["order.py"])
        config = root / ".doc-forest.yml"
        saved = config.rename(root / "saved.yml")
        try:
            config.symlink_to(root / "missing.yml")
        except (OSError, NotImplementedError):
            self.skipTest("symlinks unavailable")
        scope = {"session_id": "session-a", "project_root": self.project}
        rev = self.data(await self.call(0, "requirements.list", scope))["revision"]
        self.assert_tool_error(await self.call(0, "tasks.accept", {
            "project": self.project, **scope, "task_ids": [task], "revision": rev,
            "evidence": "已验证", "requirement_results": [],
        }), "knowledge_invalid", "forest.validate")
        self.assert_tool_error(await self.call(0, "forest.validate", {"project_root": self.project}),
                               "forest_config_invalid", ".doc-forest.yml")
        config.unlink()
        saved.rename(config)
        status = self.data(await self.call(0, "workflow.checkpoint", {
            "project": self.project, "session_id": "session-a",
        }))
        self.assertEqual(status["knowledge_review"], done["knowledge_review"])

    def disable_forest(self, root):
        (root / ".doc-forest.yml").unlink()
        (root / ".doc-forest").rename(self.base / "disabled-forest")

    @with_clients
    async def test_disabled_forest_clears_residual_review_for_delivery_and_accept(self):
        root = self.review_project()
        self.data(await self.call(0, "knowledge.upsert", {
            "project_root": self.project, "kind": "scenario", "title": "订单重试",
            "content": "一次", "related_paths": ["order.py"],
        }))
        task = await self.add_task("修改订单重试")
        await self.claim(0)
        (root / "order.py").write_text("changed")
        done = await self.finish_review_task(task, changed_paths=["order.py"])
        self.assertIn("knowledge_review", done)
        self.disable_forest(root)
        status = self.data(await self.call(0, "workflow.checkpoint", {
            "project": self.project, "session_id": "session-a",
        }))
        self.assertNotIn("knowledge_review", status)
        scope = {"session_id": "session-a", "project_root": self.project}
        rev = self.data(await self.call(0, "requirements.list", scope))["revision"]
        accepted = self.data(await self.call(0, "tasks.accept", {
            "project": self.project, **scope, "task_ids": [task], "revision": rev,
            "evidence": "已验证", "requirement_results": [],
        }))
        self.assertTrue(accepted["ok"])
        tasks = self.data(await self.call(0, "tasks.list", {"project": self.project}))["tasks"]
        self.assertEqual(tasks[0]["status"], "accepted")

    @with_clients
    async def test_complete_after_disabling_forest_skips_review(self):
        root = self.review_project()
        self.data(await self.call(0, "knowledge.upsert", {
            "project_root": self.project, "kind": "scenario", "title": "订单重试",
            "content": "一次", "related_paths": ["order.py"],
        }))
        task = await self.add_task("修改订单重试")
        await self.claim(0)
        self.disable_forest(root)
        (root / "order.py").write_text("changed")
        done = await self.finish_review_task(task, changed_paths=["order.py"])
        self.assertEqual(done, {"ok": True})

    @with_clients
    async def test_release_without_claim_token_does_not_call_release(self):
        self.review_project()
        task = await self.add_task("任务")
        with patch.object(Coordinator, "claim_token", return_value=None), \
                patch.object(Coordinator, "release", side_effect=AssertionError("released")):
            self.assert_tool_error(await self.call(0, "tasks.release", {
                "project": self.project, "agent": "A", "task_id": task,
                "session_id": "session-a", "reason": "等待",
            }), "lease_lost", "tasks.claim")

    @with_clients
    async def test_legacy_working_task_can_reclaim_release_and_review(self):
        root = self.review_project()
        self.data(await self.call(0, "knowledge.upsert", {
            "project_root": self.project, "kind": "scenario", "title": "订单重试",
            "content": "一次", "related_paths": ["order.py"],
        }))
        task = await self.add_task("修改订单重试")
        await self.claim(0)
        with sqlite3.connect(self.database) as connection:
            connection.execute("UPDATE tasks SET claim_id=NULL, knowledge_state=NULL WHERE id=?", (task,))
        release = {"project": self.project, "agent": "A", "task_id": task,
                   "session_id": "session-a", "reason": "等待"}
        self.assert_tool_error(await self.call(0, "tasks.release", release), "lease_lost", "tasks.claim")
        # Completing asks for a claim token before a legacy task can record a pending review.
        self.assert_tool_error(await self.call(0, "tasks.complete", {
            "project": self.project, "agent": "A", "task_id": task,
            "session_id": "session-a", "verification": "已验证",
        }), "lease_lost", "认领标识")
        reclaimed = self.data(await self.call(0, "tasks.claim", {
            "project": self.project, "task_id": task, "agent": "A", "session_id": "session-a",
        }))
        self.assertEqual(reclaimed["task_id"], task)
        self.data(await self.call(0, "tasks.heartbeat", {
            "project": self.project, "agent": "A", "task_id": task, "session_id": "session-a",
        }))
        self.assertTrue(self.data(await self.call(0, "tasks.release", release))["ok"])

    @with_clients
    async def test_forest_enabled_after_claim_reviews_on_complete(self):
        root = (self.base / "late-forest").resolve()
        root.mkdir()
        self.project = str(root)
        (root / "order.py").write_text("before")
        task = self.data(await self.call(0, "tasks.add", {
            "project": self.project, "title": "修改订单重试", "acceptance_criteria": ["验证"],
            "agent": "A", "session_id": "session-a",
        }))["task_id"]
        (root / ".doc-forest.yml").write_bytes((SCRIPTS.parent / "assets/doc-forest.yml").read_bytes())
        self.data(await self.call(0, "knowledge.upsert", {
            "project_root": self.project, "kind": "scenario", "title": "订单重试",
            "content": "一次", "related_paths": ["order.py"],
        }))
        (root / "order.py").write_text("after")
        done = await self.finish_review_task(task)
        self.assertIn("knowledge_review", done)

    @with_clients
    async def test_complete_and_release_map_sqlite_errors_to_state_busy(self):
        self.review_project()
        task = await self.add_task("任务")
        await self.claim(0)
        with patch.object(Coordinator, "claim_token", side_effect=sqlite3.OperationalError("database is locked")):
            self.assert_tool_error(await self.call(0, "tasks.release", {
                "project": self.project, "agent": "A", "task_id": task,
                "session_id": "session-a", "reason": "等待",
            }), "state_busy", "database is locked")
        with patch.object(Coordinator, "knowledge_baseline",
                          side_effect=sqlite3.OperationalError("database is locked")):
            self.assert_tool_error(await self.call(0, "tasks.complete", {
                "project": self.project, "agent": "A", "task_id": task,
                "session_id": "session-a", "verification": "已验证",
            }), "state_busy", "database is locked")

    @with_clients
    async def test_invalid_changed_paths_still_rejected(self):
        self.review_project()
        task = await self.add_task("新增订单架构决策")
        await self.claim(0)
        params = {"project": self.project, "task_id": task, "session_id": "session-a", "agent": "A",
                  "verification": "验证", "changed_paths": [".git/config"]}
        self.assert_tool_error(await self.call(0, "tasks.complete", params), "knowledge_invalid", "changed_paths")

    @with_clients
    async def test_complete_accepts_posix_only_changed_paths(self):
        if os.name == "nt":
            self.skipTest("POSIX-only file names")
        self.review_project()
        task = await self.add_task("修复订单重试")
        await self.claim(0)
        done = await self.finish_review_task(task, changed_paths=["docs/v1:notes.md", "assets/icon.", "dir\\file.py"])
        self.assertTrue(done["ok"])

    @with_clients
    async def test_status_checkpoint_survives_broken_knowledge(self):
        root = self.review_project()
        task = await self.add_task("新增订单架构决策")
        await self.claim(0)
        self.assertIn("knowledge_review", await self.finish_review_task(task))
        broken = root / ".doc-forest/.doc-forest/broken.md"
        broken.parent.mkdir(parents=True)
        broken.write_text("invalid")
        status = self.data(await self.call(0, "workflow.checkpoint", {
            "project": self.project, "session_id": "session-a",
        }))
        self.assertIn(task, [item["id"] for item in status["tasks"]])
        self.assertIn("knowledge_invalid", status["warning"])

    @with_clients
    async def test_retry_accepts_reasons_for_resolved_items(self):
        self.review_project()
        task = await self.add_task("新增订单架构决策；新增库存架构决策")
        await self.claim(0)
        items = (await self.finish_review_task(task))["knowledge_review"][task]["items"]
        reasons = {item["key"]: "暂不记录" for item in items}
        self.data(await self.call(0, "knowledge.upsert", {
            "project_root": self.project, "kind": "adr", "title": "订单存储", "content": "采用事件流",
        }))
        args = {"project": self.project, "project_root": self.project, "session_id": "session-a",
                "requirement_results": []}
        self.assertTrue(self.data(await self.call(0, "workflow.checkpoint", {
            **args, "knowledge_unchanged": {task: reasons},
        }))["requirements_passed"])

    @with_clients
    async def test_broken_claim_still_reviews_related_entry_after_repair(self):
        root = self.review_project()
        row = self.data(await self.call(0, "knowledge.upsert", {
            "project_root": self.project, "kind": "scenario", "title": "订单重试",
            "content": "仅重试一次", "related_paths": ["order.py"],
        }))["report"]
        broken = root / ".doc-forest/.doc-forest/broken.md"
        broken.parent.mkdir(parents=True, exist_ok=True)
        broken.write_text("invalid")
        task = await self.add_task("修复订单重试")
        params = {"project": self.project, "task_id": task, "session_id": "session-a", "agent": "A"}
        claim = self.data(await self.call(0, "tasks.claim", params))
        self.assertIn("forest.validate", claim["warning"])
        broken.unlink()
        (root / "order.py").write_text("after")
        done = self.data(await self.call(0, "tasks.complete", {**params, "verification": "已验证"}))
        self.assertTrue(done["ok"])
        self.assertIn(row["id"], str(done["knowledge_review"]))

    @with_clients
    async def test_review_only_checkpoint_does_not_gate_cross_session_tasks(self):
        self.review_project()
        task = await self.add_task("新增订单架构决策")
        await self.claim(0)
        self.assertIn("knowledge_review", await self.finish_review_task(task))
        scope = {"project_root": self.project, "session_id": "session-b"}
        rev = self.data(await self.call(1, "requirements.list", scope))["revision"]
        result = self.data(await self.call(1, "workflow.checkpoint", {
            "project": self.project, **scope, "revision": rev, "requirement_results": [],
            "task_ids": [task],
        }))
        self.assertTrue(result["requirements_passed"])
        self.assertNotIn("knowledge_review", result)
        status = self.data(await self.call(0, "workflow.checkpoint", {
            "project": self.project, "session_id": "session-a",
        }))
        self.assertIn(task, status["knowledge_review"])

    @with_clients
    async def test_kind_level_reason_may_cite_existing_entry_id(self):
        self.review_project()
        entry = self.data(await self.call(0, "knowledge.upsert", {
            "project_root": self.project, "kind": "spec", "title": "现有订单配额", "content": "订单配额 10",
            "related_paths": ["order.py"],
        }))["report"]
        task = await self.add_task("新增订单配额规则")
        await self.claim(0)
        done = await self.finish_review_task(task)
        self.assertEqual(done["knowledge_review"][task]["items"], [{"kind": "spec"}])
        delivery = {"project": self.project, "session_id": "session-a", "project_root": self.project,
                    "requirement_results": []}
        result = self.data(await self.call(0, "workflow.checkpoint", {
            **delivery, "knowledge_unchanged": {task: {entry["id"]: "已有订单配额规则覆盖"}},
        }))
        self.assertTrue(result["requirements_passed"])
        quota = self.data(await self.call(0, "knowledge.upsert", {
            "project_root": self.project, "kind": "spec", "title": "订单配额管理", "content": "配额 10",
            "related_paths": ["order.py"],
        }))["report"]
        task = await self.add_task("新增订单配额规则")
        await self.claim(0)
        done = await self.finish_review_task(task)
        self.assertEqual(done["knowledge_review"][task]["items"], [{"kind": "spec"}])
        self.data(await self.call(0, "knowledge.upsert", {
            "project_root": self.project, "kind": "spec", "title": "订单配额管理", "content": "配额 20",
            "related_paths": ["order.py"], "entry_id": quota["id"], "revision": quota["revision"],
        }))
        rev = self.data(await self.call(0, "requirements.list", {
            "project_root": self.project, "session_id": "session-a",
        }))["revision"]
        result = self.data(await self.call(0, "workflow.checkpoint", {
            **delivery, "revision": rev, "knowledge_unchanged": {task: {quota["id"]: "已更新配额管理"}},
        }))
        self.assertTrue(result["requirements_passed"])

    @with_clients
    async def test_subject_level_checks_reject_cited_entry_ids(self):
        self.review_project()
        entry = self.data(await self.call(0, "knowledge.upsert", {
            "project_root": self.project, "kind": "adr", "title": "已有决策", "content": "采用事件流",
        }))["report"]
        task = await self.add_task("新增订单和库存两项架构决策")
        await self.claim(0)
        done = await self.finish_review_task(task)
        keys = [item["key"] for item in done["knowledge_review"][task]["items"]]
        self.assertTrue(keys and all(key.startswith("adr#") for key in keys))
        delivery = {"project": self.project, "session_id": "session-a", "project_root": self.project,
                    "requirement_results": []}
        self.assert_tool_error(await self.call(0, "workflow.checkpoint", {
            **delivery, "knowledge_unchanged": {task: {entry["id"]: "已有决策覆盖"}},
        }), "knowledge_reason_invalid", "key")

    @with_clients
    async def test_complete_with_broken_forest_keeps_baseline_review(self):
        root = self.review_project()
        row = self.data(await self.call(0, "knowledge.upsert", {
            "project_root": self.project, "kind": "scenario", "title": "订单重试",
            "content": "仅重试一次", "related_paths": ["order.py"],
        }))["report"]
        task = await self.add_task("修改订单重试")
        await self.claim(0)
        (root / "order.py").write_text("after")
        broken = root / ".doc-forest/.doc-forest/broken.md"
        broken.parent.mkdir(parents=True, exist_ok=True)
        broken.write_text("invalid")
        done = await self.finish_review_task(task)
        self.assertTrue(done["ok"])
        self.assertIn("knowledge_invalid", done["warning"])
        broken.unlink()
        delivery = {"project": self.project, "session_id": "session-a", "project_root": self.project,
                    "requirement_results": []}
        self.assert_tool_error(await self.call(0, "workflow.checkpoint", delivery),
                               "knowledge_review_required", row["id"])

    @with_clients
    async def test_deferred_review_rechecks_named_entries_for_unknown_baseline(self):
        root = self.review_project()
        row = self.data(await self.call(0, "knowledge.upsert", {
            "project_root": self.project, "kind": "scenario", "title": "订单重试",
            "content": "仅重试一次", "related_paths": ["order.py"],
        }))["report"]
        broken = root / ".doc-forest/.doc-forest/broken.md"
        broken.parent.mkdir(parents=True, exist_ok=True)
        broken.write_text("invalid")
        task = await self.add_task("修改订单重试")
        params = {"project": self.project, "task_id": task, "session_id": "session-a", "agent": "A"}
        self.assertIn("forest.validate", self.data(await self.call(0, "tasks.claim", params))["warning"])
        done = self.data(await self.call(0, "tasks.complete", {**params, "verification": "已验证"}))
        self.assertTrue(done["ok"])
        self.assertIn("forest.validate", done["warning"])
        broken.unlink()
        (root / "order.py").write_text("after")
        delivery = {"project": self.project, "session_id": "session-a", "project_root": self.project,
                    "requirement_results": []}
        self.assert_tool_error(await self.call(0, "workflow.checkpoint", delivery),
                               "knowledge_review_required", row["id"])
        self.data(await self.call(0, "knowledge.upsert", {
            "project_root": self.project, "kind": "scenario", "title": "订单重试", "content": "重试两次",
            "related_paths": ["order.py"], "entry_id": row["id"], "revision": row["revision"],
        }))
        self.assertTrue(self.data(await self.call(0, "workflow.checkpoint", delivery))["requirements_passed"])

    @with_clients
    async def test_deferred_review_keeps_new_policy_checks(self):
        root = self.review_project()
        task = await self.add_task("新增订单配额规则")
        await self.claim(0)
        broken = root / ".doc-forest/.doc-forest/broken.md"
        broken.parent.mkdir(parents=True, exist_ok=True)
        broken.write_text("invalid")
        done = await self.finish_review_task(task)
        self.assertTrue(done["ok"])
        self.assertIn("forest.validate", done["warning"])
        broken.unlink()
        delivery = {"project": self.project, "session_id": "session-a", "project_root": self.project,
                    "requirement_results": []}
        self.assert_tool_error(await self.call(0, "workflow.checkpoint", delivery),
                               "knowledge_review_required", '"kind": "spec"')

    @with_clients
    async def test_deferred_review_keeps_changed_paths(self):
        root = self.review_project()
        (root / "other.py").write_text("v1")
        first = self.data(await self.call(0, "knowledge.upsert", {
            "project_root": self.project, "kind": "scenario", "title": "订单重试",
            "content": "仅重试一次", "related_paths": ["order.py"],
        }))["report"]
        second = self.data(await self.call(0, "knowledge.upsert", {
            "project_root": self.project, "kind": "scenario", "title": "缓存刷新",
            "content": "仅刷新一次", "related_paths": ["other.py"],
        }))["report"]
        task = await self.add_task("修改订单重试和缓存刷新")
        await self.claim(0)
        (root / "order.py").write_text("after")
        (root / "other.py").write_text("after")
        broken = root / ".doc-forest/.doc-forest/broken.md"
        broken.parent.mkdir(parents=True, exist_ok=True)
        broken.write_text("invalid")
        done = await self.finish_review_task(task, changed_paths=["order.py"])
        self.assertTrue(done["ok"])
        self.assertIn("forest.validate", done["warning"])
        broken.unlink()
        status = self.data(await self.call(0, "workflow.checkpoint", {
            "project": self.project, "session_id": "session-a",
        }))["knowledge_review"][task]
        self.assertEqual([item["id"] for item in status["items"]], [first["id"]])
        self.assertNotIn(second["id"], str(status))

    @with_clients
    async def test_deferred_review_normalizes_string_changed_paths(self):
        root = self.review_project()
        (root / "other.py").write_text("v1")
        first = self.data(await self.call(0, "knowledge.upsert", {
            "project_root": self.project, "kind": "scenario", "title": "订单重试",
            "content": "仅重试一次", "related_paths": ["order.py"],
        }))["report"]
        second = self.data(await self.call(0, "knowledge.upsert", {
            "project_root": self.project, "kind": "scenario", "title": "缓存刷新",
            "content": "仅刷新一次", "related_paths": ["other.py"],
        }))["report"]
        task = await self.add_task("修改订单重试和缓存刷新")
        await self.claim(0)
        (root / "order.py").write_text("after")
        (root / "other.py").write_text("after")
        broken = root / ".doc-forest/.doc-forest/broken.md"
        broken.parent.mkdir(parents=True, exist_ok=True)
        broken.write_text("invalid")
        done = await self.finish_review_task(task, changed_paths="order.py")
        self.assertTrue(done["ok"])
        self.assertIn("forest.validate", done["warning"])
        broken.unlink()
        status = self.data(await self.call(0, "workflow.checkpoint", {
            "project": self.project, "session_id": "session-a",
        }))["knowledge_review"][task]
        self.assertEqual([item["id"] for item in status["items"]], [first["id"]])
        self.assertNotIn(second["id"], str(status))

    @with_clients
    async def test_deferred_review_uses_completion_stamps(self):
        root = self.review_project()
        (root / "report.py").write_text("v1")
        self.data(await self.call(0, "knowledge.upsert", {
            "project_root": self.project, "kind": "scenario", "title": "报表导出",
            "content": "仅导出一次", "related_paths": ["report.py"],
        }))
        task = await self.add_task("检查报表导出")
        await self.claim(0)
        broken = root / ".doc-forest/.doc-forest/broken.md"
        broken.parent.mkdir(parents=True, exist_ok=True)
        broken.write_text("invalid")
        self.assertTrue((await self.finish_review_task(task))["ok"])
        (root / "report.py").write_text("later")
        broken.unlink()
        status = self.data(await self.call(0, "workflow.checkpoint", {
            "project": self.project, "session_id": "session-a",
        }))
        self.assertNotIn("knowledge_review", status)

    @with_clients
    async def test_deferred_review_surfaces_scan_warning(self):
        root = self.review_project()
        (root / "assets").mkdir()
        (root / "assets/a.txt").write_text("a")
        (root / "assets/b.txt").write_text("b")
        self.data(await self.call(0, "knowledge.upsert", {
            "project_root": self.project, "kind": "scenario", "title": "资源清单",
            "content": "仅两项", "related_paths": ["assets"],
        }))
        with patch.object(forest_knowledge, "DIRECTORY_LIMIT", 1):
            task = await self.add_task("检查资源清单")
            await self.claim(0)
            broken = root / ".doc-forest/.doc-forest/broken.md"
            broken.parent.mkdir(parents=True, exist_ok=True)
            broken.write_text("invalid")
            done = await self.finish_review_task(task)
            self.assertTrue(done["ok"])
            broken.unlink()
            status = self.data(await self.call(0, "workflow.checkpoint", {
                "project": self.project, "session_id": "session-a",
            }))
        self.assertIn("knowledge_scan_partial", status.get("warning", ""))

    @with_clients
    async def test_deferred_warning_survives_failed_delivery(self):
        root = self.review_project()
        (root / "assets").mkdir()
        (root / "assets/a.txt").write_text("a")
        (root / "assets/b.txt").write_text("b")
        entry = self.data(await self.call(0, "knowledge.upsert", {
            "project_root": self.project, "kind": "scenario", "title": "资源清单",
            "content": "仅两项", "related_paths": ["assets"],
        }))["report"]
        with patch.object(forest_knowledge, "DIRECTORY_LIMIT", 1):
            task = await self.add_task("修改资源清单")
            await self.claim(0)
            broken = root / ".doc-forest/.doc-forest/broken.md"
            broken.parent.mkdir(parents=True, exist_ok=True)
            broken.write_text("invalid")
            self.assertTrue((await self.finish_review_task(task))["ok"])
            broken.unlink()
            delivery = {"project": self.project, "session_id": "session-a", "project_root": self.project,
                        "requirement_results": []}
            first = await self.call(0, "workflow.checkpoint", delivery)
            self.assertTrue(first.is_error)
            self.assertIn("knowledge_scan_partial", str(first))
            resolved = {**delivery, "knowledge_unchanged": {task: {entry["id"]: "仅修改说明"}}}
            self.assert_tool_error(await self.call(0, "workflow.checkpoint", resolved),
                                   "forest_invalid", "assets")
            self.assert_tool_error(await self.call(0, "workflow.checkpoint", delivery),
                                   "knowledge_review_required", entry["id"])
            mirror = root / ".doc-forest"
            info = (mirror / "info.yml").read_text()
            (mirror / "assets").mkdir()
            (mirror / "assets/info.yml").write_text(info)
            (mirror / "info.yml").write_text(info + "directories:\n  - name: assets\n")
            result = self.data(await self.call(0, "workflow.checkpoint", resolved))
        self.assertIn("knowledge_scan_partial", result.get("warning", ""))

    @with_clients
    async def test_deferred_empty_result_is_frozen(self):
        root = self.review_project()
        broken = root / ".doc-forest/.doc-forest/broken.md"
        broken.parent.mkdir(parents=True, exist_ok=True)
        broken.write_text("invalid")
        task = await self.add_task("检查订单重试")
        params = {"project": self.project, "task_id": task, "session_id": "session-a", "agent": "A"}
        self.assertIn("forest.validate", self.data(await self.call(0, "tasks.claim", params))["warning"])
        self.assertTrue((await self.finish_review_task(task))["ok"])
        broken.unlink()
        status = self.data(await self.call(0, "workflow.checkpoint", {
            "project": self.project, "session_id": "session-a",
        }))
        self.assertNotIn("knowledge_review", status)
        self.data(await self.call(0, "knowledge.upsert", {
            "project_root": self.project, "kind": "spec", "title": "订单重试", "content": "一次",
            "related_paths": ["order.py"],
        }))
        result = self.data(await self.call(0, "workflow.checkpoint", {
            "project": self.project, "session_id": "session-a", "project_root": self.project,
            "requirement_results": [],
        }))
        self.assertTrue(result["requirements_passed"])
        self.assertNotIn("knowledge_review", result)

    @with_clients
    async def test_deferred_path_only_hint_is_not_replayed(self):
        root = self.review_project()
        row = self.data(await self.call(0, "knowledge.upsert", {
            "project_root": self.project, "kind": "scenario", "title": "订单重试",
            "content": "仅重试一次", "related_paths": ["order.py"],
        }))["report"]
        task = await self.add_task("重构模块")
        await self.claim(0)
        (root / "order.py").write_text("after")
        broken = root / ".doc-forest/.doc-forest/broken.md"
        broken.parent.mkdir(parents=True, exist_ok=True)
        broken.write_text("invalid")
        self.assertTrue((await self.finish_review_task(task, changed_paths=["order.py"]))["ok"])
        broken.unlink()
        session = {"project": self.project, "session_id": "session-a"}
        first = self.data(await self.call(0, "workflow.checkpoint", session))
        self.assertIn("knowledge_hint", first.get("warning", ""))
        replay = self.data(await self.call(0, "workflow.checkpoint", session))
        self.assertIn("knowledge_hint", replay.get("warning", ""))
        self.data(await self.call(0, "knowledge.upsert", {
            "project_root": self.project, "kind": "scenario", "title": "订单重试", "content": "重试两次",
            "related_paths": ["order.py"], "entry_id": row["id"], "revision": row["revision"],
        }))
        second = self.data(await self.call(0, "workflow.checkpoint", session))
        self.assertNotIn("knowledge_hint", second.get("warning", ""))

    @with_clients
    async def test_invalid_changed_paths_rejected_without_forest(self):
        self.project = str(self.base.resolve())
        task = await self.add_task("调整导出")
        await self.claim(0)
        params = {"project": self.project, "task_id": task, "session_id": "session-a", "agent": "A",
                  "verification": "验证", "changed_paths": ["../outside"]}
        self.assert_tool_error(await self.call(0, "tasks.complete", params), "knowledge_invalid", "changed_paths")

    @with_clients
    async def test_reaccept_with_reasons_clears_knowledge_review(self):
        root = self.review_project()
        row = self.data(await self.call(0, "knowledge.upsert", {
            "project_root": self.project, "kind": "scenario", "title": "订单重试",
            "content": "仅重试一次", "related_paths": ["order.py"],
        }))["report"]
        task = await self.add_task("修改订单重试")
        await self.claim(0)
        (root / "order.py").write_text("after")
        done = await self.finish_review_task(task, changed_paths=["order.py"])
        self.assertIn(row["id"], str(done["knowledge_review"]))
        scope = {"project_root": self.project, "session_id": "session-a"}
        rev = self.data(await self.call(0, "requirements.list", scope))["revision"]
        result = self.data(await self.call(0, "tasks.accept", {
            **scope, "project": self.project, "task_ids": [task], "evidence": "回归通过",
            "revision": rev, "requirement_results": [],
            "knowledge_unchanged": {task: {row["id"]: "仅调整实现"}},
        }))
        self.assertTrue(result["ok"])
        self.assertNotIn("knowledge_review", result)
        reasons = {task: {row["id"]: "仅调整实现"}}
        rev = self.data(await self.call(0, "requirements.list", scope))["revision"]
        self.assertTrue(self.data(await self.call(0, "workflow.checkpoint", {
            **scope, "project": self.project, "revision": rev, "requirement_results": [],
            "knowledge_unchanged": reasons,
        }))["requirements_passed"])
        self.assertEqual(self.data(await self.call(0, "tasks.clean_accepted", {
            "project": self.project,
        }))["removed"], [task])
        rev = self.data(await self.call(0, "requirements.list", scope))["revision"]
        self.assertTrue(self.data(await self.call(0, "workflow.checkpoint", {
            **scope, "project": self.project, "revision": rev, "requirement_results": [],
            "knowledge_unchanged": reasons,
        }))["requirements_passed"])

    @with_clients
    async def test_broken_claim_edit_shortcut_after_repair(self):
        root = self.review_project()
        record = {"project_root": self.project, "title": "订单重试", "content": "一次",
                  "kind": "scenario", "related_paths": ["order.py"]}
        row = self.data(await self.call(0, "knowledge.upsert", record))["report"]
        broken = root / ".doc-forest/.doc-forest/broken.md"
        broken.parent.mkdir(parents=True, exist_ok=True)
        broken.write_text("invalid")
        added = self.data(await self.call(0, "tasks.add", {
            "project": self.project, "agent": "A", "session_id": "session-a",
            "title": "修改订单重试", "acceptance_criteria": ["验证"],
        }))
        self.assertIn("forest.validate", added.get("warning", ""))
        task = added["task_id"]
        broken.unlink()
        self.data(await self.call(0, "knowledge.read", {
            "project_root": self.project, "entry_id": row["id"], "session_id": "session-a", "task_id": task,
        }))
        changed = self.data(await self.call(0, "knowledge.upsert", {
            **record, "entry_id": row["id"], "content": "两次",
            "agent": "A", "session_id": "session-a", "task_id": task,
        }))["report"]
        self.assertNotEqual(changed["revision"], row["revision"])

    @with_clients
    async def test_reasons_for_already_resolved_task_are_ignored(self):
        root = self.review_project()
        entry = self.data(await self.call(0, "knowledge.upsert", {
            "project_root": self.project, "kind": "scenario", "title": "订单重试",
            "content": "仅重试一次", "related_paths": ["order.py"],
        }))["report"]
        task = await self.add_task("修改订单重试")
        await self.claim(0)
        (root / "order.py").write_text("after")
        self.assertIn(entry["id"], str((await self.finish_review_task(task, changed_paths=["order.py"]))["knowledge_review"]))
        delivery = {"project": self.project, "session_id": "session-a", "project_root": self.project,
                    "requirement_results": []}
        reasons = {task: {entry["id"]: "仅调整实现"}}
        self.assertTrue(self.data(await self.call(0, "workflow.checkpoint", {
            **delivery, "knowledge_unchanged": reasons,
        }))["requirements_passed"])
        rev = self.data(await self.call(0, "requirements.list", {
            "project_root": self.project, "session_id": "session-a",
        }))["revision"]
        self.assertTrue(self.data(await self.call(0, "workflow.checkpoint", {
            **delivery, "revision": rev, "knowledge_unchanged": reasons,
        }))["requirements_passed"])

    @with_clients
    async def test_corrupt_baseline_or_criteria_reports_state_invalid(self):
        self.review_project()
        self.data(await self.call(0, "knowledge.upsert", {
            "project_root": self.project, "kind": "scenario", "title": "订单重试",
            "content": "仅重试一次", "related_paths": ["order.py"],
        }))
        task = await self.add_task("修改订单重试")
        await self.claim(0)
        with sqlite3.connect(self.database) as connection:
            connection.execute("UPDATE tasks SET knowledge_state='not json' WHERE id=?", (task,))
        params = {"project": self.project, "task_id": task, "session_id": "session-a", "agent": "A",
                  "verification": "已验证"}
        self.assert_tool_error(await self.call(0, "tasks.complete", params), "state_invalid", "知识基线")
        for corrupt in ("null", "[]", '{"foo": 1}', '{"entries": [], "paths": {}}'):
            with sqlite3.connect(self.database) as connection:
                connection.execute("UPDATE tasks SET knowledge_state=? WHERE id=?", (corrupt, task))
            with self.subTest(baseline=corrupt):
                self.assert_tool_error(await self.call(0, "tasks.complete", params), "state_invalid", "知识基线")
        baseline = json.dumps({"entries": {}, "paths": {}, "incomplete": False})
        with sqlite3.connect(self.database) as connection:
            connection.execute("UPDATE tasks SET knowledge_state=?, acceptance_criteria='null' WHERE id=?",
                               (baseline, task))
        self.assert_tool_error(await self.call(0, "tasks.complete", params), "state_invalid", "格式无效")

    @with_clients
    async def test_complete_without_claim_keeps_specific_knowledge_message(self):
        self.review_project()
        task = await self.add_task("修改订单重试")
        await self.claim(0)
        baseline = json.dumps({"entries": {}, "paths": {}, "incomplete": False})
        with sqlite3.connect(self.database) as connection:
            connection.execute("UPDATE tasks SET knowledge_state=?, claim_id=NULL WHERE id=?", (baseline, task))
        params = {"project": self.project, "task_id": task, "session_id": "session-a", "agent": "A",
                  "verification": "已验证"}
        self.assert_tool_error(await self.call(0, "tasks.complete", params), "lease_lost", "认领标识")

    @with_clients
    async def test_corrupt_done_knowledge_state_reports_state_invalid(self):
        root = self.review_project()
        self.data(await self.call(0, "knowledge.upsert", {
            "project_root": self.project, "kind": "scenario", "title": "订单重试",
            "content": "仅重试一次", "related_paths": ["order.py"],
        }))
        task = await self.add_task("修改订单重试")
        await self.claim(0)
        (root / "order.py").write_text("after")
        self.assertIn("knowledge_review", await self.finish_review_task(task, changed_paths=["order.py"]))
        for corrupt in ("not json", "[]", '{"spec": 5}'):
            with sqlite3.connect(self.database) as connection:
                connection.execute("UPDATE tasks SET knowledge_state=? WHERE id=?", (corrupt, task))
            with self.subTest(state=corrupt):
                status = self.data(await self.call(0, "workflow.checkpoint", {
                    "project": self.project, "session_id": "session-a",
                }))
                self.assertIn("state_invalid", status.get("warning", ""))
                delivery = {"project": self.project, "session_id": "session-a", "project_root": self.project,
                            "requirement_results": []}
                self.assert_tool_error(await self.call(0, "workflow.checkpoint", delivery),
                                       "state_invalid", "知识复核状态损坏")

    @with_clients
    async def test_entry_created_during_task_is_not_pending(self):
        self.review_project()
        task = await self.add_task("修改导出格式")
        await self.claim(0)
        record = {"project_root": self.project, "kind": "spec", "title": "导出格式",
                  "content": "导出为 CSV", "related_paths": ["order.py"]}
        created = self.data(await self.call(0, "knowledge.upsert", record))["report"]
        scope = {"project_root": self.project, "session_id": "session-a", "task_id": task}
        self.data(await self.call(0, "knowledge.read", {**scope, "entry_id": created["id"]}))
        edited = self.data(await self.call(0, "knowledge.upsert", {
            **record, "entry_id": created["id"], "content": "导出为 TSV",
            "agent": "A", "session_id": "session-a", "task_id": task,
        }))["report"]
        self.assertNotEqual(edited["revision"], created["revision"])
        self.assertEqual(await self.finish_review_task(task), {"ok": True})
        delivery = {"project": self.project, "session_id": "session-a", "project_root": self.project,
                    "requirement_results": []}
        self.assertTrue(self.data(await self.call(0, "workflow.checkpoint", delivery))["requirements_passed"])

    @with_clients
    async def test_non_accepting_review_maps_database_errors(self):
        root = self.review_project()
        row = self.data(await self.call(0, "knowledge.upsert", {
            "project_root": self.project, "kind": "scenario", "title": "订单重试",
            "content": "仅重试一次", "related_paths": ["order.py"],
        }))["report"]
        task = await self.add_task("修改订单重试")
        await self.claim(0)
        (root / "order.py").write_text("after")
        self.assertIn("knowledge_review", await self.finish_review_task(task, changed_paths=["order.py"]))

        @contextmanager
        def broken(*args, **kwargs):
            raise sqlite3.OperationalError("database is locked")
            yield

        with patch.object(Coordinator, "knowledge_review", broken):
            self.assert_tool_error(await self.call(0, "workflow.checkpoint", {
                "project": self.project, "session_id": "session-a", "project_root": self.project,
                "requirement_results": [],
                "knowledge_unchanged": {task: {row["id"]: "仅调整实现"}},
            }), "state_busy", "状态库")

    @with_clients
    async def test_shortcut_after_completion_requires_revision(self):
        self.review_project()
        record = {"project_root": self.project, "title": "订单重试", "content": "一次",
                  "kind": "scenario", "related_paths": ["order.py"]}
        row = self.data(await self.call(0, "knowledge.upsert", record))["report"]
        task = self.data(await self.call(0, "tasks.add", {
            "project": self.project, "agent": "A", "session_id": "session-a",
            "title": "修改订单重试", "acceptance_criteria": ["验证"],
        }))["task_id"]
        scope = {"session_id": "session-a", "task_id": task}
        self.data(await self.call(0, "knowledge.read", {
            "project_root": self.project, **scope, "task": "订单重试",
        }))
        self.assertTrue((await self.finish_review_task(task))["ok"])
        self.assert_tool_error(await self.call(0, "knowledge.upsert", {
            **record, **scope, "agent": "A", "entry_id": row["id"], "content": "两次",
        }), "revision_required", "knowledge.read")

    @with_clients
    async def test_empty_knowledge_offsets_is_noop_for_delivery(self):
        root = self.review_project()
        row = self.data(await self.call(0, "knowledge.upsert", {
            "project_root": self.project, "kind": "scenario", "title": "订单重试",
            "content": "仅重试一次", "related_paths": ["order.py"],
        }))["report"]
        task = await self.add_task("修改订单重试")
        await self.claim(0)
        (root / "order.py").write_text("after")
        self.assertIn("knowledge_review", await self.finish_review_task(task, changed_paths=["order.py"]))
        delivery = {"project": self.project, "session_id": "session-a", "project_root": self.project,
                    "requirement_results": [], "knowledge_offsets": {}}
        self.assert_tool_error(await self.call(0, "workflow.checkpoint", delivery),
                               "knowledge_review_required", row["id"])
        result = self.data(await self.call(0, "workflow.checkpoint", {
            **delivery, "knowledge_unchanged": {task: {row["id"]: "仅调整实现"}},
        }))
        self.assertTrue(result["requirements_passed"])

    @with_clients
    async def test_reason_validation_distinguishes_malformed_and_out_of_scope(self):
        root = self.review_project()
        self.data(await self.call(0, "knowledge.upsert", {
            "project_root": self.project, "kind": "scenario", "title": "订单重试",
            "content": "仅重试一次", "related_paths": ["order.py"],
        }))
        task = await self.add_task("修改订单重试")
        await self.claim(0)
        (root / "order.py").write_text("after")
        self.assertIn("knowledge_review", await self.finish_review_task(task, changed_paths=["order.py"]))
        delivery = {"project": self.project, "session_id": "session-a", "project_root": self.project,
                    "requirement_results": []}
        self.assert_tool_error(await self.call(0, "workflow.checkpoint", {
            **delivery, "knowledge_unchanged": {task: {}},
        }), "knowledge_reason_invalid", "非空映射")
        self.assert_tool_error(await self.call(0, "workflow.checkpoint", {
            **delivery, "knowledge_unchanged": {"TASK-999": {"adr": "无变化"}},
        }), "knowledge_reason_invalid", "不在待核对范围")

    @with_clients
    async def test_malformed_deferred_materialized_state_reports_state_invalid(self):
        self.review_project()
        task = await self.add_task("新增订单架构决策")
        await self.claim(0)
        await self.finish_review_task(task)
        baseline = json.dumps({"entries": {}, "paths": {}, "incomplete": False})
        good = {"deferred": baseline, "title": "新增订单架构决策", "criteria": [], "verification": "已验证",
                "materialized": {}, "notes": []}
        malformed = [
            {**good, "notes": None},
            {**good, "deferred": json.dumps({"entries": 5, "incomplete": False})},
            {key: value for key, value in good.items() if key != "title"},
            {key: value for key, value in good.items() if key != "criteria"},
            {key: value for key, value in good.items() if key != "verification"},
            {**good, "title": 5},
            {**good, "criteria": "x"},
            {**good, "verification": ["x"]},
            {**good, "stamps": []},
            {**good, "partial": "yes"},
            {**good, "changed_paths": "order.py"},
        ]
        for payload in malformed:
            with sqlite3.connect(self.database) as connection:
                connection.execute("UPDATE tasks SET knowledge_state=? WHERE id=?",
                                   (json.dumps(payload), task))
            with self.subTest(payload=payload):
                status = self.data(await self.call(0, "workflow.checkpoint", {
                    "project": self.project, "session_id": "session-a",
                }))
                self.assertIn("state_invalid", status.get("warning", ""))

    @with_clients
    async def test_review_without_forest_is_inert(self):
        self.project = str(self.base.resolve())
        with patch("forest_knowledge.index", side_effect=AssertionError("unexpected scan")):
            task = await self.add_task("新增架构决策")
            self.assertEqual(await self.claim(0), task)
            self.assertEqual(await self.finish_review_task(task), {"ok": True})
            status = self.data(await self.call(0, "workflow.checkpoint", {
                "project": self.project, "session_id": "session-a",
            }))
            self.assertNotIn("knowledge_review", status)
        self.assertFalse((self.base / ".doc-forest").exists())

    @with_clients
    async def test_knowledge_delivery_is_shared_only_within_one_task(self):
        scope = {"session_id": "session-a", "task_id": "TASK-001"}
        projects = []
        for name in ("project-a", "project-b"):
            root = self.base / name
            root.mkdir()
            (root / ".doc-forest.yml").write_bytes(
                (SCRIPTS.parent / "assets/doc-forest.yml").read_bytes()
            )
            (root / ".doc-forest").mkdir()
            (root / ".doc-forest/info.yml").write_text(
                'schema_version: "1.0"\npurpose: 服务\ncontents_summary: 订单\n', encoding="utf-8"
            )
            projects.append({"project_root": str(root)})
        record = {**projects[0], "kind": "scenario", "title": "订单重试", "content": "仅限一次"}
        reference = {**projects[0], "kind": "context", "title": "同步工具",
                     "content": "1234567 build.py", "related_paths": ["build.py"]}
        skipped = self.data(await self.call(0, "knowledge.upsert", reference))["report"]
        self.assertEqual(skipped, {"skipped": "reference_only"})
        self.assertFalse((self.base / "project-a/.doc-forest/.doc-forest").exists())
        saved = self.data(await self.call(0, "knowledge.upsert", {
            **reference, "keep_reference": True,
        }))["report"]
        for tool in ("forest.locate_readonly", "forest.locate"):
            result = self.data(await self.call(0, tool, {
                **projects[0], "paths": ["build.py"], "task": "调整编译参数",
            }))["report"]
            self.assertNotIn("knowledge", result)
        detail = self.data(await self.call(0, "knowledge.read", {**projects[0], "entry_id": saved["id"]}))
        self.assertEqual(detail["report"]["content"], reference["content"])
        row = self.data(await self.call(0, "knowledge.upsert", record))["report"]
        stored = self.base / "project-a" / row["path"]
        copy = self.base / "project-b" / row["path"]
        copy.parent.mkdir(parents=True, exist_ok=True)
        copy.write_bytes(stored.read_bytes())

        async def query(tool, **changes):
            args = {**projects[0], **scope, "task": "订单重试", **changes}
            return self.data(await self.call(1, tool, args))["report"].get("knowledge", [])

        self.assertEqual(await query("forest.locate_readonly", knowledge_limit=0), [])
        self.assertEqual(len(await query("forest.locate_readonly")), 1)
        self.assertEqual(await query("forest.locate", task="修改订单重试"), [])
        self.assertEqual(await query("knowledge.read"), [])
        self.assertEqual(len(await query("knowledge.read", task_id="TASK-002")), 1)
        self.assertEqual(len(await query("knowledge.read", session_id="session-b")), 1)
        self.assertEqual(len(await query("knowledge.read", **projects[1])), 1)
        for _ in range(2):
            full = self.data(await self.call(2, "knowledge.read", {
                **projects[0], **scope, "entry_id": row["id"],
            }))["report"]
            self.assertEqual(full["content"], "仅限一次")
        self.data(await self.call(0, "knowledge.upsert", {
            **record, "entry_id": row["id"], "revision": row["revision"], "content": "最多两次",
        }))
        self.assertEqual([hit["content"] for hit in await query("knowledge.read")], ["最多两次"])
        self.assertEqual(await query("forest.locate_readonly"), [])
        self.assert_tool_error(await self.call(0, "knowledge.read", {
            **projects[0], "task_id": "TASK-001", "task": "订单重试",
        }), "knowledge_scope_invalid", "session_id")

    @with_clients
    async def test_workflow_requirements_and_forest_use_external_state(self):
        project_root = self.base / "project"
        source = project_root / "src"
        source.mkdir(parents=True)
        (project_root / ".doc-forest").mkdir()
        (project_root / ".doc-forest.yml").write_text(
            'schema_version: "1.0"\n'
            'write_check:\n  excluded_paths: []\n'
            'forest:\n  allowlist: []\n  excluded_paths: []\n',
            encoding="utf-8",
        )
        (project_root / ".doc-forest" / "info.yml").write_text(
            'schema_version: "1.0"\n'
            'purpose: 测试项目\n'
            'contents_summary: 购买恢复\n'
            'directories:\n  - name: src\n',
            encoding="utf-8",
        )
        (source / "main.py").write_text(
            "def restore_purchase():\n    return True\n", encoding="utf-8"
        )
        (project_root / ".doc-forest" / "src" / "info.yml").parent.mkdir()
        (project_root / ".doc-forest" / "src" / "info.yml").write_text(
            'schema_version: "1.0"\n'
            'purpose: 购买恢复模块\n'
            'contents_summary: 恢复购买实现\n'
            'files:\n  - name: main.py\n    purpose: 恢复购买入口\n',
            encoding="utf-8",
        )
        bootstrap = self.data(
            await self.call(
                0,
                "workflow.bootstrap",
                {
                    "project": str(project_root),
                    "session_id": "session-a",
                    "project_root": str(project_root),
                },
            )
        )
        self.assertEqual(bootstrap["requirements"]["requirements"], [])
        upserted = self.data(
            await self.call(
                0,
                "requirements.upsert",
                {
                    "session_id": "session-a",
                    "project_root": str(project_root),
                    "text": "不得删除用户数据",
                },
            )
        )
        self.assertEqual(upserted["result"]["id"], "REQ-001")
        document = self.data(
            await self.call(
                1,
                "requirements.list",
                {"session_id": "session-a", "project_root": str(project_root)},
            )
        )["document"]
        self.assertEqual(document["requirements"][0]["text"], "不得删除用户数据")
        other_session = self.data(
            await self.call(
                2,
                "workflow.bootstrap",
                {
                    "project": str(project_root),
                    "session_id": "session-b",
                    "project_root": str(project_root),
                },
            )
        )
        self.assertEqual(other_session["requirements"]["requirements"], [])
        readonly_located = self.data(await self.call(0, "forest.locate_readonly", {
            "project_root": str(project_root), "task": "恢复购买", "keywords": ["restore"],
        }))["report"]
        self.assertFalse((self.database.parent / "cache").exists())
        located = self.data(
            await self.call(
                0,
                "forest.locate",
                {
                    "project_root": str(project_root),
                    "task": "恢复购买",
                    "keywords": ["restore"],
                },
            )
        )["report"]
        self.assertIn("src/main.py", [item["path"] for item in located["locations"]])
        self.assertEqual(readonly_located["locations"], located["locations"])
        self.assertNotIn("cache", located)
        self.assertNotIn("score", located["locations"][0])
        self.assertNotIn("navigation", located)
        full = self.data(await self.call(0, "forest.locate_readonly", {
            "project_root": str(project_root), "task": "恢复购买", "keywords": ["restore"],
            "details": True,
        }))["report"]
        self.assertIn("score", full["locations"][0])
        self.assertIn("scan", full)
        self.assertFalse(full["cache"]["enabled"])
        (source / "test_main.py").write_text("def test_restore(): pass\n")
        focused = self.data(await self.call(0, "forest.locate_readonly", {
            "project_root": str(project_root), "task": "restore_purchase", "paths": ["src/main.py"],
        }))["report"]
        self.assertEqual(focused["first_tests"], ["src/test_main.py"])
        self.assertIn("--tb=short", focused["test_hint"])
        self.assertEqual(focused["locations"][0]["definitions"], {"restore_purchase": [[1, 2]]})
        (source / "test_main.py").unlink()
        (source / "second.py").write_text("def restore_second(): pass\n")
        for method in ("forest.locate", "forest.locate_readonly"):
            args = {"project_root": str(project_root), "task": "restore"}
            top = self.data(await self.call(0, method, args))["report"]
            both = self.data(await self.call(0, method, {**args, "max_results": 2}))["report"]
            self.assertEqual(len(both["locations"]), 2)
            self.assertEqual(top["locations"], both["locations"][:1])
            self.assertEqual(top["alternative_paths"], [both["locations"][1]["path"]])
            self.assertNotIn("alternative_paths", both)
            self.assertEqual(top["scan"]["omitted_candidates"], 1)
        empty = self.data(await self.call(0, "forest.locate_readonly", {
            "project_root": str(project_root), "task": "unlikelysymbolxyz",
        }))["report"]
        self.assertEqual(empty, {"locations": []})
        cache = self.database.parent / "cache"
        before = {file: file.stat().st_mtime_ns for file in cache.iterdir()}
        self.data(await self.call(0, "forest.locate_readonly", {
            "project_root": str(project_root), "task": "恢复购买", "keywords": ["restore"],
        }))
        self.assertEqual({file: file.stat().st_mtime_ns for file in cache.iterdir()}, before)

        project_args = {"project_root": str(project_root)}
        record = self.data(await self.call(0, "knowledge.upsert", {
            **project_args, "title": "恢复购买", "content": "重复回调只发一次奖励",
            "kind": "scenario", "related_paths": ["src/main.py"],
        }))["report"]
        self.assertEqual(record["path"], ".doc-forest/.doc-forest/src/scenarios.md")
        for tool in ("forest.locate_readonly", "forest.locate"):
            hits = self.data(await self.call(1, tool, {**project_args, "task": "恢复购买"}))["report"]
            self.assertEqual(hits["knowledge"][0]["id"], record["id"])
            self.assertEqual(hits["knowledge"][0]["content"], "重复回调只发一次奖励")
            self.assertNotIn("path", hits["knowledge"][0])
            self.assertIn("无需重读", hits["knowledge_hint"])
            verbose = self.data(await self.call(1, tool, {
                **project_args, "task": "恢复购买", "details": True,
            }))["report"]["knowledge"][0]
            self.assertEqual(verbose["match"], "title")
            self.assertFalse(verbose["truncated"])
            self.assertEqual(verbose["path"], record["path"])
        detail = self.data(await self.call(2, "knowledge.read", {
            **project_args, "entry_id": record["id"],
        }))["report"]
        self.assertEqual(detail["content"], "重复回调只发一次奖励")
        self.assertEqual(detail["revision"], record["revision"])
        with patch("coordination.forest_access.find_context", side_effect=AssertionError("scanned source")):
            search = self.data(await self.call(1, "knowledge.read", {
                **project_args, "task": "恢复购买",
            }))["report"]
        self.assertEqual(search["knowledge"][0]["id"], record["id"])
        self.assertIn("无需重读", search["knowledge_hint"])
        for kind in ("spec", "architecture", "glossary", "runbook"):
            created = self.data(await self.call(0, "knowledge.upsert", {
                **project_args, "kind": kind, "title": "恢复购买", "content": f"{kind} 说明",
            }))["report"]
            filtered = self.data(await self.call(1, "knowledge.read", {
                **project_args, "task": "恢复购买", "kind": kind,
            }))["report"]
            self.assertEqual([hit["id"] for hit in filtered["knowledge"]], [created["id"]])
            full = self.data(await self.call(2, "knowledge.read", {
                **project_args, "entry_id": created["id"],
            }))["report"]
            self.assertEqual(full["kind"], kind)
            self.assertEqual(full["content"], f"{kind} 说明")
        long_note = self.data(await self.call(0, "knowledge.upsert", {
            **project_args, "kind": "runbook", "title": "恢复购买步骤", "content": "操作步骤" * 90,
        }))["report"]
        page = self.data(await self.call(0, "knowledge.read", {
            **project_args, "task": "恢复购买步骤", "limit": 1,
        }))["report"]
        self.assertEqual(page["knowledge"][0]["id"], long_note["id"])
        self.assertTrue(page["knowledge"][0]["truncated"])
        self.assertNotIn("content", page["knowledge"][0])
        self.assertIn("knowledge.read", page["knowledge_hint"])
        self.assertNotIn("无需重读", page["knowledge_hint"])
        self.assertEqual(page["knowledge_next"], 1)
        self.assert_tool_error(await self.call(0, "knowledge.upsert", {
            **project_args, "title": "恢复购买", "content": "冲突", "kind": "scenario",
            "entry_id": record["id"], "revision": "old",
        }), "revision_mismatch", "重新读取")
        validation = self.data(
            await self.call(0, "forest.validate", {"project_root": str(project_root)})
        )["report"]
        self.assertTrue(validation["valid"], validation)
        self.assertFalse((project_root / ".cache").exists())
        self.assertFalse((project_root / ".todos.yml").exists())
        self.assertTrue(any((self.base / "state" / "cache").glob("*.sqlite")))

    @with_clients
    async def test_bootstrap_recovers_requirement_and_unapplied_decision(self):
        project_root = self.base / "project"
        project_root.mkdir()
        session = {"session_id": "session-a", "project_root": str(project_root)}
        workflow = {**session, "project": self.project}
        requirement = self.data(await self.call(
            0, "requirements.upsert", {**session, "text": "保留存量订单"},
        ))["result"]["id"]
        fields = {
            "project": self.project,
            "session_id": "session-a",
            "scope": "session",
            "kind": "decision",
            "question": "取消包含已发货商品的订单时，是否只取消未发货项？",
            "reason": "现有实现只能整单取消，决定会改变验收用例",
            "context": "建议仅取消未发货项，以保留已发货记录。",
            "requirement_ids": [requirement],
        }
        question = self.data(await self.call(0, "questions.ask", fields))["question_id"]
        duplicate = self.data(await self.call(0, "questions.ask", fields))["question_id"]
        self.assertEqual(duplicate, question)
        binding = self.data(await self.call(1, "workflow.bind_project", {
            "project_root": str(project_root), "legacy_aliases": [self.project],
        }))
        before = self.data(await self.call(1, "workflow.bootstrap", workflow))
        question = binding["relocated_ids"][self.project][question]
        workflow["project"] = before["project"]
        self.assertEqual(before["open_questions"][0]["requirement_ids"], [requirement])
        self.assertEqual(before["open_questions"][0]["reason"], fields["reason"])
        self.assertEqual(before["open_questions"][0]["context"], fields["context"])
        self.assertEqual(before["unapplied_decisions"], [])
        apply = {"project": workflow["project"], "session_id": "session-a", "question_id": question}
        self.assertTrue((await self.call(0, "questions.apply", apply)).is_error)
        self.data(await self.call(0, "questions.answer", {
            **apply, "answer": "只取消未发货项",
        }))
        resumed = self.data(await self.call(1, "workflow.bootstrap", workflow))
        self.assertEqual(resumed["requirements"]["requirements"][0]["id"], requirement)
        self.assertEqual(resumed["open_questions"], [])
        self.assertEqual(resumed["unapplied_decisions"][0]["answer"], "只取消未发货项")
        other = self.data(await self.call(2, "workflow.bootstrap", {**workflow, "session_id": "session-b"}))
        self.assertEqual(other["unapplied_decisions"], [])
        self.assertTrue((await self.call(2, "questions.apply", {**apply, "session_id": "session-b"})).is_error)
        self.data(await self.call(1, "questions.apply", apply))
        after = self.data(await self.call(0, "workflow.bootstrap", workflow))
        self.assertEqual(after["unapplied_decisions"], [])

    @with_clients
    async def test_delivery_checkpoint_requires_current_evidence_before_task_acceptance(self):
        project_root = self.base / "project"
        project_root.mkdir()
        session = {"session_id": "session-a", "project_root": str(project_root)}
        workflow = {**session, "project": self.project}
        requirement = self.data(await self.call(
            0, "requirements.upsert", {**session, "text": "保留存量订单"},
        ))["result"]["id"]
        task = await self.add_task("实现取消订单")
        self.assertEqual(await self.claim(0), task)
        self.data(await self.call(0, "tasks.complete", {
            "project": self.project, "agent": "A", "session_id": "session-a", "task_id": task, "verification": "取消流程已测试",
        }))
        coordination = self.data(await self.call(0, "workflow.checkpoint", {
            "project": self.project, "session_id": "session-a",
        }))
        self.assertIsNone(coordination["requirements_passed"])
        binding = self.data(await self.call(0, "workflow.bind_project", {
            "project_root": str(project_root), "legacy_aliases": [self.project],
        }))
        baseline = self.data(await self.call(0, "workflow.bootstrap", workflow))
        task = binding["relocated_ids"][self.project][task]
        workflow.update(project=baseline["project"], revision=baseline["revision"])
        delivery = {**workflow, "task_ids": [task], "user_evidence": "同意提交"}
        no_revision = {key: val for key, val in delivery.items() if key != "revision"}
        self.assertTrue((await self.call(0, "workflow.checkpoint", no_revision)).is_error)
        self.assertTrue((await self.call(0, "workflow.checkpoint", {**delivery, "requirement_results": []})).is_error)
        review = {"requirement_id": requirement, "status": "unmet", "evidence": "存量订单回归失败", "reason": "已有订单仍被删除"}
        failed = self.data(await self.call(0, "workflow.checkpoint", {**delivery, "requirement_results": [review]}))
        self.assertFalse(failed["requirements_passed"])
        self.assertEqual(failed["tasks"][0]["status"], "done")
        self.assertEqual(failed["cleaned"], [])
        resumed = self.data(await self.call(1, "workflow.bootstrap", workflow))
        self.assertEqual(resumed["requirements"]["response_review"]["results"], [review])
        self.assertTrue((await self.call(0, "workflow.checkpoint", delivery)).is_error)
        reviewed = {"requirement_id": requirement, "status": "met", "evidence": "存量订单回归通过"}
        passed_without_acceptance = self.data(await self.call(0, "workflow.checkpoint", {
            **workflow, "task_ids": [task], "requirement_results": [reviewed],
        }))
        self.assertTrue(passed_without_acceptance["requirements_passed"])
        self.assertEqual(passed_without_acceptance["tasks"][0]["status"], "done")
        passed = self.data(await self.call(0, "workflow.checkpoint", {**delivery, "requirement_results": [reviewed]}))
        self.assertTrue(passed["requirements_passed"])
        self.assertEqual(passed["cleaned"], [task])

    @with_clients
    async def test_explicit_inheritance_has_provenance_and_requires_fresh_current_session_review(self):
        root = self.base / "project"
        root.mkdir()
        source = {"session_id": "session-a", "project_root": str(root)}
        target = {**source, "session_id": "session-b"}
        source_id = self.data(await self.call(0, "requirements.upsert", {**source, "text": "兼容旧订单"}))["result"]["id"]
        original = self.data(await self.call(0, "requirements.list", source))
        reviewed = {"requirement_id": source_id, "status": "met", "evidence": "仅对旧会话有效"}
        self.data(await self.call(0, "requirements.review", {**source, "revision": original["revision"], "results": [reviewed]}))
        question = self.data(await self.call(0, "questions.ask", {
            "project": str(root), "session_id": "session-a", "question": "保留旧配置吗？",
        }))["question_id"]
        self.data(await self.call(0, "questions.answer", {
            "project": str(root), "session_id": "session-a", "question_id": question, "answer": "保留",
        }))
        fresh = self.data(await self.call(1, "workflow.bootstrap", {**target, "project": str(root)}))
        self.assertEqual(fresh["requirements"]["requirements"], [])
        self.assertEqual(fresh["open_questions"], [])
        self.assertEqual(self.data(await self.call(1, "questions.list", {
            "project": str(root), "session_id": "session-b",
        }))["questions"], [])
        inheritance = {**target, "source_session_id": "session-a", "source_item_id": source_id}
        self.assertTrue((await self.call(1, "requirements.inherit", {**inheritance, "user_evidence": ""})).is_error)
        approved = {**inheritance, "user_evidence": "请沿用"}
        req_id = self.data(await self.call(1, "requirements.inherit", approved))["result"]["id"]
        self.assertEqual(self.data(await self.call(1, "requirements.inherit", approved))["result"]["id"], req_id)
        decision = self.data(await self.call(1, "requirements.inherit", {**approved, "source_item_id": question}))["result"]["id"]
        current = self.data(await self.call(1, "requirements.list", target))
        imported, imported_decision = current["document"]["requirements"]
        self.assertEqual(json.loads(imported["source_quote"].removeprefix("沿用来源 ")), {
            "会话": "session-a", "条目": source_id, "用户依据": "请沿用",
        })
        self.assertIn(question, imported_decision["source_quote"])
        self.assertIn("保留旧配置吗？", imported_decision["text"])
        self.assertEqual(current["document"]["response_review"], {"results": []})
        evidence = [{**reviewed, "requirement_id": item_id, "evidence": "本会话回归通过"} for item_id in (req_id, decision)]
        self.assertTrue((await self.call(1, "requirements.review", {**target, "revision": original["revision"], "results": evidence})).is_error)
        for text in ("修改中的要求", "兼容旧订单"):
            self.data(await self.call(1, "requirements.upsert", {**target, "requirement_id": req_id, "text": text}))
        self.assertTrue((await self.call(1, "requirements.review", {**target, "revision": current["revision"], "results": evidence})).is_error)
        latest = self.data(await self.call(1, "requirements.list", target))
        self.data(await self.call(1, "requirements.review", {**target, "revision": latest["revision"], "results": evidence}))

    @with_clients
    async def test_bootstrap_does_not_bind_an_unverified_legacy_key(self):
        root = self.base / "canonical"
        root.mkdir()
        await self.add_task("legacy")
        result = await self.call(0, "workflow.bootstrap", {
            "project": self.project, "project_root": str(root), "session_id": "session-a",
        })
        self.assertTrue(result.is_error)
        self.assertEqual(self.data(await self.call(0, "tasks.list", {"project": str(root)}))["tasks"], [])

    @with_clients
    async def test_migration_reports_ambiguous_requirements_and_resolves_qualified_references(self):
        root = self.base / "canonical"
        root.mkdir()
        scope = {"project_root": str(root), "session_id": "session-a"}
        legacy = await self.add_task("legacy")
        canonical = self.data(await self.call(0, "tasks.add", {
            "project": str(root), "title": "canonical", "acceptance_criteria": ["verified"],
        }))["task_id"]
        self.assertEqual(legacy, canonical)
        request = {**scope, "text": "task requirement", "scope": "task", "expires_when": "task done"}
        item_id = self.data(await self.call(0, "requirements.upsert", {
            **request, "task_ids": [legacy],
        }))["result"]["id"]
        explicitly_linked = self.data(await self.call(0, "requirements.upsert", {
            **request, "task_ids": [f"{root}::{canonical}"],
        }))["result"]["id"]
        binding = self.data(await self.call(0, "workflow.bind_project", {
            "project_root": str(root), "legacy_aliases": [self.project],
        }))
        moved = binding["relocated_ids"][self.project][legacy]
        current = self.data(await self.call(0, "requirements.list", scope))
        self.assertEqual(current["task_reference_conflicts"], [{
            "requirement_id": item_id, "task_id": legacy,
            "candidates": {str(root.resolve()): canonical, self.project: moved},
        }])
        check = {**scope, "project": str(root), "revision": current["revision"], "requirement_results": [
            {"requirement_id": item, "status": "met", "evidence": "tested"}
            for item in (item_id, explicitly_linked)
        ]}
        self.assertTrue((await self.call(0, "workflow.checkpoint", check)).is_error)
        self.data(await self.call(0, "requirements.upsert", {
            **request, "requirement_id": item_id, "task_ids": [f"{self.project}::{legacy}"],
        }))
        fixed = self.data(await self.call(0, "workflow.bootstrap", {**scope, "project": str(root)}))
        self.assertEqual(fixed["task_reference_conflicts"], [])
        self.assertEqual([entry["task_ids"] for entry in fixed["requirements"]["requirements"]], [[moved], [canonical]])
        self.assertTrue(self.data(await self.call(0, "workflow.checkpoint", {
            **check, "revision": fixed["revision"],
        }))["requirements_passed"])

    @with_clients
    async def test_task_acceptance_cannot_bypass_unmet_review(self):
        root = self.base / "canonical"
        root.mkdir()
        self.project = str(root)
        task_id = await self.add_task("done")
        await self.claim(0)
        self.data(await self.call(0, "tasks.complete", {
            "project": self.project, "task_id": task_id, "agent": "A", "session_id": "session-a", "verification": "tested",
        }))
        scope = {"project_root": self.project, "session_id": "session-a"}
        item_id = self.data(await self.call(0, "requirements.upsert", {**scope, "text": "expected"}))["result"]["id"]
        rev = self.data(await self.call(0, "requirements.list", scope))["revision"]
        accept = {"project": self.project, "task_ids": [task_id], "evidence": "approved"}
        self.assertTrue((await self.call(0, "tasks.accept", accept)).is_error)
        check = {**accept, **scope, "revision": rev}
        for tool, extra in (("tasks.accept", accept), ("workflow.checkpoint", {})):
            response = await self.call(0, tool, {
                **scope, "project": self.project, **extra, "revision": rev, "requirement_results": [],
            })
            self.assert_tool_error(response, "review_invalid", item_id)
        unmet = {"requirement_id": item_id, "status": "unmet", "reason": "mismatch", "evidence": "tested"}
        self.assertTrue((await self.call(0, "tasks.accept", {**check, "requirement_results": [unmet]})).is_error)
        self.assertEqual(self.data(await self.call(0, "tasks.clean_accepted", {"project": self.project}))["removed"], [])
        met = {"requirement_id": item_id, "status": "met", "evidence": "passed"}
        self.assertTrue(self.data(await self.call(0, "tasks.accept", {**check, "requirement_results": [met]}))["ok"])

    @with_clients
    async def test_inheritance_preserves_task_scope_and_v142_yaml_shape(self):
        root = self.base / "canonical"
        root.mkdir()
        source = {"project_root": str(root), "session_id": "session-a"}
        target = {**source, "session_id": "session-b"}
        original = self.data(await self.call(0, "requirements.upsert", {
            **source, "text": "temporary", "scope": "task", "task_ids": ["TASK-001"], "expires_when": "task done",
        }))["result"]["id"]
        self.data(await self.call(1, "requirements.inherit", {
            **target, "source_session_id": source["session_id"], "source_item_id": original, "user_evidence": "approved",
        }))
        document = self.data(await self.call(1, "requirements.list", target))["document"]
        item = document["requirements"][0]
        self.assertEqual(item["scope"], "task")
        self.assertEqual(item["task_ids"], ["TASK-001"])
        self.assertEqual(item["expires_when"], "task done")
        self.assertIn(original, item["source_quote"])
        self.assertIn(source["session_id"], item["source_quote"])
        self.assertEqual(set(document), {"schema_version", "session", "next_requirement_number", "requirements", "response_review"})
        self.assertNotIn("origin", item)

    @with_clients
    async def test_shared_executor_cannot_mutate_lease_without_own_session(self):
        item = await self.add_task("leased")
        await self.claim(0)
        ref = {"project": self.project, "task_id": item, "agent": "A"}
        for tool, extra in (("tasks.heartbeat", {}), ("tasks.complete", {"verification": "verified"})):
            self.assertTrue((await self.call(1, tool, {**ref, **extra})).is_error)
            self.assertTrue((await self.call(1, tool, {**ref, **extra, "session_id": "session-b"})).is_error)
            self.assertTrue(self.data(await self.call(0, tool, {**ref, **extra, "session_id": "session-a"}))["ok"])

    @with_clients
    async def test_v142_answer_can_only_mutate_legacy_project_questions(self):
        from coordination.core import Coordinator
        prior = Coordinator(self.database).ask_question(self.project, "session-a", "legacy open", "project")
        params = {"project": self.project, "answer": "confirmed"}
        self.assertTrue(self.data(await self.call(0, "questions.answer", {**params, "question_id": prior}))["ok"])
        new = self.data(await self.call(1, "questions.ask", {
            "project": self.project, "session_id": "session-b", "question": "new open",
        }))["question_id"]
        self.assertTrue((await self.call(0, "questions.answer", {**params, "question_id": new})).is_error)

    @with_clients
    async def test_unbound_old_absolute_key_targets_its_own_question(self):
        import sqlite3

        root = self.base.resolve() / "canonical"
        root.mkdir()
        alias = root.with_name("legacy-link")
        try:
            alias.symlink_to(root, target_is_directory=True)
        except OSError as exc:
            self.skipTest(f"不能创建目录链接: {exc}")
        with sqlite3.connect(self.database) as store:
            for key, text in ((str(root), "canonical question"), (str(alias), "legacy question")):
                store.execute("INSERT INTO counters VALUES (?, 'questions', 2)", (key,))
                store.execute(
                    """INSERT INTO questions (project, id, session_id, scope, question, status)
                       VALUES (?, 'Q-001', 'session-a', 'project', ?, 'open')""", (key, text),
                )
        self.data(await self.call(0, "questions.answer", {
            "project": str(alias), "question_id": "Q-001", "answer": "legacy answer",
        }))
        binding = self.data(await self.call(0, "workflow.bind_project", {
            "project_root": str(root), "legacy_aliases": [str(alias)],
        }))
        questions = self.data(await self.call(0, "questions.list", {
            "project": str(root), "session_id": "session-a",
        }))["questions"]
        self.assertEqual([(item["question"], item["answer"]) for item in questions], [
            ("canonical question", None), ("legacy question", "legacy answer"),
        ])
        self.assertEqual(binding["relocated_ids"][str(alias)]["Q-001"], "Q-002")

    @with_clients
    async def test_batch_reports_all_blockers_without_disclosing_other_sessions(self):
        root = self.base / "batch"
        root.mkdir()
        self.project = str(root)
        ready, first, second = [await self.add_task(str(i)) for i in range(3)]
        for task in (ready, first, second):
            self.assertEqual(await self.claim(0), task)
            await self.complete(0, task)
        for index, task in enumerate((first, second)):
            self.data(await self.call(index, "requirements.upsert", {
                "project_root": self.project, "session_id": f"private-{index}",
                "text": "private requirement", "task_ids": [task],
            }))
        scope = {"session_id": "target", "project_root": self.project}
        revision = self.data(await self.call(0, "requirements.list", scope))["revision"]
        invalid = await self.call(0, "tasks.accept", {
            **scope, "project": self.project, "task_ids": [ready, ready, "TASK-999"],
            "revision": revision, "requirement_results": [], "evidence": "approved",
        })
        self.assert_tool_error(invalid, "acceptance_invalid", f"{ready}, TASK-999")
        for tool, key in (("tasks.accept", "evidence"), ("workflow.checkpoint", "user_evidence")):
            response = await self.call(0, tool, {
                **scope, "project": self.project, "task_ids": [ready, second, first],
                "revision": revision, "requirement_results": [], key: "approved",
            })
            self.assert_tool_error(response, "task_requirements_blocked", f"{first}, {second}")
            message = response.content[0].text
            self.assertNotIn("private", message)
            self.assertNotIn(ready, message)
            tasks = self.data(await self.call(0, "tasks.list", {"project": self.project}))["tasks"]
            self.assertEqual([task["status"] for task in tasks], ["done"] * 3)

    @with_clients
    async def test_acceptance_respects_task_requirements_in_their_own_session(self):
        root = self.base / "canonical"
        root.mkdir()
        self.project = str(root)
        task = await self.add_task("restore")
        other = await self.add_task("unrelated")
        for item in (task, other):
            self.assertEqual(await self.claim(0), item)
            self.assertTrue(await self.complete(0, item))
        source = {"project_root": str(root), "session_id": "session-a"}
        target = {**source, "session_id": "session-b"}
        req = self.data(await self.call(0, "requirements.upsert", {
            **source, "text": "restore record 42", "scope": "task", "task_ids": [task], "expires_when": "task done",
        }))["result"]["id"]
        source_revision = self.data(await self.call(0, "requirements.list", source))["revision"]
        target_revision = self.data(await self.call(1, "requirements.list", target))["revision"]
        unchecked = {**target, "project": self.project, "revision": target_revision, "requirement_results": []}
        for source_status in (None, "unmet", "not_applicable"):
            if source_status:
                result = {"requirement_id": req, "status": source_status, "evidence": "restore incomplete"}
                if source_status == "unmet":
                    result["reason"] = "record 42 missing"
                self.data(await self.call(0, "requirements.review", {**source, "revision": source_revision, "results": [result]}))
            for tool, evidence_key in (("tasks.accept", "evidence"), ("workflow.checkpoint", "user_evidence")):
                self.assertTrue((await self.call(1, tool, {
                    **unchecked, "task_ids": [task], evidence_key: "accept restore",
                })).is_error)
        unrelated = self.data(await self.call(1, "workflow.checkpoint", {
            **unchecked, "task_ids": [other], "user_evidence": "accept unrelated",
        }))
        self.assertEqual(unrelated["cleaned"], [other])
        self.data(await self.call(0, "requirements.review", {
            **source, "revision": source_revision,
            "results": [{"requirement_id": req, "status": "met", "evidence": "verified that record 42 is present"}],
        }))
        self.data(await self.call(0, "requirements.upsert", {
            **source, "requirement_id": req, "text": "restore records 42 and 43",
        }))
        self.assertTrue((await self.call(1, "tasks.accept", {
            **unchecked, "task_ids": [task], "evidence": "accept restore",
        })).is_error)
        updated_revision = self.data(await self.call(0, "requirements.list", source))["revision"]
        self.data(await self.call(0, "requirements.review", {
            **source, "revision": updated_revision,
            "results": [{"requirement_id": req, "status": "met", "evidence": "verified both records"}],
        }))
        delivered = self.data(await self.call(1, "workflow.checkpoint", {
            **unchecked, "task_ids": [task], "user_evidence": "accept restore",
        }))
        self.assertEqual(delivered["cleaned"], [task])

    async def prepare_delivery(self):
        root = self.base / "delivery-project"
        root.mkdir()
        self.project = str(root)
        task = await self.add_task("verified task")
        self.assertEqual(await self.claim(0), task)
        await self.complete(0, task)
        session = {"project_root": self.project, "session_id": "session-a"}
        baseline = self.data(await self.call(0, "workflow.bootstrap", {**session, "project": self.project}))
        return {
            **session, "project": self.project, "revision": baseline["revision"],
            "requirement_results": [], "task_ids": [task], "user_evidence": "approved",
        }

    def requirements_file(self, session_id):
        key = hashlib.sha256(session_id.encode()).hexdigest()
        return self.database.parent / "sessions" / key / "requirements.yml"

    @with_clients
    async def test_failed_batch_preserves_review_and_reports_mixed_errors(self):
        delivery = await self.prepare_delivery()
        delivery.pop("user_evidence")
        scope = {"session_id": "session-a", "project_root": self.project}
        other = await self.add_task("previously reviewed")
        self.assertEqual(await self.claim(0), other)
        await self.complete(0, other)
        req = self.data(await self.call(0, "requirements.upsert", {
            **scope, "text": "previous check", "task_ids": [other],
        }))["result"]["id"]
        revision = self.data(await self.call(0, "requirements.list", scope))["revision"]
        original = {"requirement_id": req, "status": "met", "evidence": "verified"}
        self.data(await self.call(0, "requirements.review", {
            **scope, "revision": revision, "results": [original],
        }))
        path = self.requirements_file("session-a")
        before = path.read_bytes()
        delivery.update(revision=revision, requirement_results=[{**original, "status": "not_applicable"}])
        task = delivery["task_ids"][0]
        for blocked in (False, True):
            if blocked:
                self.data(await self.call(1, "requirements.upsert", {
                    **scope, "session_id": "session-b", "task_ids": [task], "text": "private check",
                }))
            for tool, key in (("tasks.accept", "evidence"), ("workflow.checkpoint", "user_evidence")):
                response = await self.call(0, tool, {
                    **delivery, key: "approved", "task_ids": [task, "TASK-999"],
                })
                self.assert_tool_error(response, "acceptance_invalid", "TASK-999")
                if blocked:
                    self.assert_tool_error(response, "task_requirements_blocked", task)
                    self.assertNotIn("private check", response.content[0].text)
                    self.assert_tool_error(await self.call(0, tool, {**delivery, key: "approved"}),
                                           "task_requirements_blocked", task)
                self.assertEqual(path.read_bytes(), before)
        tasks = self.data(await self.call(0, "tasks.list", {"project": self.project}))["tasks"]
        self.assertEqual([row["status"] for row in tasks], ["done", "done"])

    @with_clients
    async def test_delivery_reports_current_session_errors(self):
        delivery = await self.prepare_delivery()
        delivery.pop("user_evidence")
        other = self.base / "other"
        other.mkdir()
        for tool, key in (("tasks.accept", "evidence"), ("workflow.checkpoint", "user_evidence")):
            self.assert_tool_error(await self.call(0, tool, {
                **delivery, "project": str(other), "project_root": str(other), key: "approved",
            }), "project_mismatch", "session_id")
        self.requirements_file("session-a").unlink()
        self.assert_tool_error(await self.call(0, "tasks.accept", {**delivery, "evidence": "approved"}),
                               "session_state_invalid", "恢复")

    @with_clients
    async def test_checkpoint_only_loads_requirements_for_the_current_project(self):
        delivery = await self.prepare_delivery()
        other_root = self.base / "other-project"
        other_root.mkdir()
        source = {"project_root": self.project, "session_id": "session-b"}
        other = {"project_root": str(other_root), "session_id": "session-c"}
        self.data(await self.call(1, "requirements.upsert", {
            **source, "text": "preserve the record", "scope": "task", "task_ids": delivery["task_ids"],
            "expires_when": "task accepted",
        }))
        self.data(await self.call(2, "requirements.upsert", {**other, "text": "unrelated requirement"}))
        same_project_file = self.requirements_file("session-b")
        original = same_project_file.read_bytes()
        self.requirements_file("session-c").write_bytes(b"invalid: [\n")
        same_project_file.write_bytes(b"invalid: [\n")
        self.assertTrue((await self.call(0, "workflow.checkpoint", delivery)).is_error)
        same_project_file.unlink()
        self.assertTrue((await self.call(0, "workflow.checkpoint", delivery)).is_error)
        self.assertTrue((await self.call(1, "requirements.list", source)).is_error)
        self.assertFalse(same_project_file.exists())
        same_project_file.write_bytes(original)
        self.assertTrue((await self.call(0, "workflow.checkpoint", delivery)).is_error)
        baseline = self.data(await self.call(1, "requirements.list", source))
        self.data(await self.call(1, "requirements.review", {
            **source, "revision": baseline["revision"],
            "results": [{"requirement_id": "REQ-001", "status": "met", "evidence": "record present"}],
        }))
        self.assertEqual(self.data(await self.call(0, "workflow.checkpoint", delivery))["cleaned"], delivery["task_ids"])

    @with_clients
    async def test_checkpoint_indexes_legacy_requirements_on_restart(self):
        delivery = await self.prepare_delivery()
        other_root = self.base / "other-project"
        other_root.mkdir()
        # Reproduce files written before the ownership index existed.
        source_file = self.requirements_file("legacy-source")
        other_file = self.requirements_file("legacy-other")
        for path, session_id, root in (
            (source_file, "legacy-source", Path(self.project)), (other_file, "legacy-other", other_root),
        ):
            initialize_requirements(Namespace(file=path, session_id=session_id, project_root=root, command="init"))
        upsert_requirement(Namespace(
            file=source_file, session_id="legacy-source", project_root=Path(self.project), command="upsert",
            id=None, text="preserve the legacy record", polarity=None, scope="task",
            task_id=delivery["task_ids"], source_quote=None, expires_when="task accepted",
        ))
        original_other = other_file.read_bytes()
        # If even the legacy ownership header is unreadable, acceptance fails closed.
        other_file.write_bytes(b"unreadable header: [\n")
        await self.stop_server()
        await self.start_server()
        await self.open_clients()
        self.assertTrue((await self.call(0, "workflow.checkpoint", delivery)).is_error)
        other_file.write_bytes(original_other + b"\ninvalid: [\n")
        self.assertTrue((await self.call(0, "workflow.checkpoint", delivery)).is_error)
        source = {"project_root": self.project, "session_id": "legacy-source"}
        baseline = self.data(await self.call(1, "requirements.list", source))
        self.data(await self.call(1, "requirements.review", {
            **source, "revision": baseline["revision"],
            "results": [{"requirement_id": "REQ-001", "status": "met", "evidence": "legacy record present"}],
        }))
        self.assertEqual(self.data(await self.call(0, "workflow.checkpoint", delivery))["cleaned"], delivery["task_ids"])

    @with_clients
    async def test_commit_failure_restores_review(self):
        delivery = await self.prepare_delivery()
        path = self.requirements_file(delivery["session_id"])
        before = path.read_bytes()
        connect = Coordinator._connect

        def deny_commit(coordinator):
            db = connect(coordinator)
            db.set_authorizer(lambda op, arg, *_: sqlite3.SQLITE_DENY
                              if op == sqlite3.SQLITE_TRANSACTION and arg == "COMMIT" else sqlite3.SQLITE_OK)
            return db

        with patch.object(Coordinator, "_connect", deny_commit):
            result = await self.call(0, "workflow.checkpoint", delivery)
        self.assertEqual(path.read_bytes(), before)
        self.assert_tool_error(result, "acceptance_rolled_back", "回滚")
        self.assertEqual(self.data(await self.call(0, "workflow.checkpoint", delivery))["cleaned"], delivery["task_ids"])

    @with_clients
    async def test_final_audit_failure_reports_committed_cleanup(self):
        delivery = await self.prepare_delivery()
        append = state_audit.append_event

        def fail_end(path, event):
            if event["event"] == "committed":
                with path.open("ab") as stream:
                    stream.write(b'{"event":"committed","text":"\xe6')
                raise OSError("audit unavailable")
            append(path, event)

        with patch.object(state_audit, "append_event", fail_end):
            response = self.data(await self.call(0, "workflow.checkpoint", delivery))
        self.assertEqual(response["cleaned"], delivery["task_ids"])
        self.assertIn("audit_pending", response["warning"])
        self.assertEqual(self.data(await self.call(0, "tasks.list", {"project": self.project}))["tasks"], [])
        await self.stop_server()
        await self.start_server()
        await self.open_clients()
        log = self.requirements_file(delivery["session_id"]).with_name("requirements-audit.jsonl")
        entries = [json.loads(line) for line in log.read_text().splitlines()]
        reviews = [row for row in entries if row["operation"] == "review"]
        self.assertEqual([row["event"] for row in reviews], ["prepared", "committed"])
        self.assertEqual(reviews[0]["operation_id"], reviews[1]["operation_id"])

    @with_clients
    async def test_restart_restores_uncommitted_review_and_isolates_bad_journal(self):
        delivery = await self.prepare_delivery()
        path = self.requirements_file(delivery["session_id"])
        before = path.read_bytes()
        other = {"session_id": "other", "project_root": self.project}
        self.data(await self.call(1, "requirements.list", other))
        await self.stop_server()
        journal = state_audit.ReviewJournal(path, lambda *_: False)
        journal.operation = {"operation_id": "crash", "session_id": delivery["session_id"], "operation": "review"}
        journal.stage("interrupted")
        path.write_text("interrupted")
        bad = self.requirements_file("other").with_name("acceptance.pending.json")
        bad.write_text("{")
        await self.start_server()
        await self.open_clients()
        self.assertEqual(path.read_bytes(), before)
        self.assertFalse(journal.pending.exists())
        self.assert_tool_error(await self.call(1, "requirements.list", other), "recovery_pending", "恢复")
        self.assertTrue(bad.exists())
        self.data(await self.call(0, "requirements.list_readonly", {
            "session_id": delivery["session_id"], "project_root": self.project,
        }))

    @with_clients
    async def test_checkpoint_rolls_back_acceptance_and_can_retry_failed_cleanup(self):
        delivery = await self.prepare_delivery()
        path = self.requirements_file(delivery["session_id"])
        before = path.read_bytes()
        with sqlite3.connect(self.database) as connection:
            connection.execute("""
                CREATE TRIGGER fail_cleanup BEFORE DELETE ON tasks
                BEGIN SELECT RAISE(ABORT, 'simulated cleanup failure'); END
            """)
        self.assertTrue((await self.call(0, "workflow.checkpoint", delivery)).is_error)
        self.assertEqual(path.read_bytes(), before)
        tasks = self.data(await self.call(0, "tasks.list", {"project": self.project}))["tasks"]
        self.assertEqual(tasks[0]["status"], "done")
        self.assertIsNone(tasks[0]["acceptance_evidence"])
        events = self.data(await self.call(0, "events.list", {"project": self.project}))["events"]
        self.assertNotIn("accepted", [event["action"] for event in events])
        with sqlite3.connect(self.database) as connection:
            connection.execute("DROP TRIGGER fail_cleanup")
        self.assertEqual(self.data(await self.call(0, "workflow.checkpoint", delivery))["cleaned"], delivery["task_ids"])

    @with_clients
    async def test_editing_inherited_quote_preserves_legacy_and_new_provenance(self):
        root = self.base / "canonical"
        root.mkdir()
        source = {"project_root": str(root), "session_id": "session-a"}
        target = {**source, "session_id": "session-b"}
        original = self.data(await self.call(0, "requirements.upsert", {**source, "text": "original"}))["result"]["id"]
        legacy_quote = f"来源会话 session-a，条目 {original}\n用户依据：旧授权"
        legacy_id = self.data(await self.call(1, "requirements.upsert", {
            **target, "text": "legacy import", "source_quote": legacy_quote,
        }))["result"]["id"]
        inherited_id = self.data(await self.call(1, "requirements.inherit", {
            **target, "source_session_id": "session-a", "source_item_id": original,
            "user_evidence": "本轮授权\n第二行",
        }))["result"]["id"]
        for item_id in (legacy_id, inherited_id):
            for quote in ("新的用户原话", "第二条用户原话", "updated"):
                self.data(await self.call(1, "requirements.upsert", {
                    **target, "requirement_id": item_id, "text": "updated", "source_quote": quote,
                }))
            items = self.data(await self.call(1, "requirements.list", target))["document"]["requirements"]
            quote = next(item["source_quote"] for item in items if item["id"] == item_id)
            self.assertIn("session-a", quote)
            self.assertIn(original, quote)
            self.assertIn("旧授权" if item_id == legacy_id else "本轮授权", quote)
            self.assertNotIn("第二条用户原话", quote)

    @with_clients
    async def test_lists_page_by_cursor_without_repeating_rows(self):
        tasks = [await self.add_task(f"待办 {number}") for number in range(4)]
        params = {"project": self.project, "limit": 2}
        first = self.data(await self.call(0, "tasks.list", params))
        second = self.data(await self.call(0, "tasks.list", {**params, "after": first["next_after"]}))
        self.assertEqual([item["id"] for item in first["tasks"] + second["tasks"]], tasks)
        self.assertIsNone(second["next_after"])
        first_events = self.data(await self.call(0, "events.list", params))
        second_events = self.data(await self.call(0, "events.list", {**params, "after": first_events["next_after"]}))
        self.assertLess(first_events["events"][-1]["sequence"], second_events["events"][0]["sequence"])
        self.assertTrue((await self.call(0, "events.list", {**params, "limit": 101})).is_error)

    @with_clients
    async def test_http_service_restart_recovers_external_state(self):
        task_id = await self.add_task("重启恢复")
        self.assertEqual(await self.claim(0), task_id)
        await self.complete(0, task_id)
        await self.stop_server()
        await self.start_server()
        await self.open_clients()
        tasks = self.data(await self.call(2, "tasks.list", {"project": self.project}))["tasks"]
        self.assertEqual(tasks[0]["id"], task_id)
        self.assertEqual(tasks[0]["status"], "done")
        self.assertTrue(self.database.is_file())
        self.assertNotIn(self.base / "project", self.database.parents)


if __name__ == "__main__":
    unittest.main()
