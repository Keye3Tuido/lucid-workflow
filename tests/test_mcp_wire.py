import asyncio
import hashlib
import json
import logging
import sqlite3
import sys
import tempfile
import unittest
from argparse import Namespace
from contextlib import AsyncExitStack
from functools import wraps
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "lucid-workflow" / "scripts"
sys.path.insert(0, str(SCRIPTS))

try:
    import uvicorn
    from mcp import Client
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
        with patch("coordination.mcp_server.find_context", side_effect=AssertionError("scanned source")):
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
