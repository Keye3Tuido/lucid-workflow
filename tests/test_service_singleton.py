import asyncio
import io
import json
import logging
import logging.config
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import zipfile
from contextlib import AsyncExitStack, redirect_stderr
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "lucid-workflow" / "scripts"
sys.path.insert(0, str(SCRIPTS))

try:
    from mcp import Client
except ImportError:
    Client = None


def tool_data(result):
    if result.is_error:
        raise AssertionError(result)
    return result.structured_content


async def exercise_three_clients(url, project):
    async with AsyncExitStack() as stack:
        clients = [await stack.enter_async_context(Client(url)) for _ in range(3)]
        for client in clients:
            assert client.protocol_version == "2026-07-28"
        created = await clients[0].call_tool(
            "tasks.add",
            {
                "project": project,
                "title": "单实例后台任务",
                "acceptance_criteria": ["单实例验收条件"],
            },
        )
        task_id = tool_data(created)["task_id"]
        identities = [("A", "session-a"), ("B", "session-b"), ("C", "session-c")]
        results = await asyncio.gather(
            *(
                client.call_tool(
                    "tasks.claim_next",
                    {"project": project, "agent": agent, "session_id": session},
                )
                for client, (agent, session) in zip(clients, identities)
            )
        )
        claimed = [tool_data(result)["task_id"] for result in results]
        assert [value for value in claimed if value] == [task_id]
        winner = claimed.index(task_id)
        completed = await clients[winner].call_tool(
            "tasks.complete",
            {
                "project": project,
                "agent": identities[winner][0],
                "session_id": identities[winner][1],
                "task_id": task_id,
                "verification": "三客户端单实例验证通过",
            },
        )
        assert tool_data(completed)["ok"] is True


async def read_tasks(url, project):
    async with Client(url) as client:
        result = await client.call_tool("tasks.list", {"project": project})
        return tool_data(result)["tasks"]


@unittest.skipUnless(Client is not None, "需要安装 mcp==2.3.0")
class ServiceSingletonExperiments(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.base = Path(self.temporary.name)
        self.state = self.base / "state"
        self.state.mkdir()
        self.endpoint_path = self.state / "endpoint.json"
        self.processes = []
        self.project = "singleton-project"

    def tearDown(self):
        for process in self.processes:
            if process.poll() is None:
                process.kill()
            # Drain and close both pipes before the next test captures stderr.
            process.communicate(timeout=10)
        self.temporary.cleanup()

    def start_process(self):
        process = subprocess.Popen(
            [sys.executable, "-B", "-m", "coordination.service_process", "--state-dir", str(self.state)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env={"PYTHONPATH": str(SCRIPTS)},
        )
        self.processes.append(process)
        return process

    def wait_ready(self, process):
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if process.poll() is not None:
                _, error = process.communicate()
                self.fail(f"服务提前退出 {process.returncode}: {error}")
            try:
                content = json.loads(self.endpoint_path.read_text(encoding="utf-8"))
            except (FileNotFoundError, json.JSONDecodeError):
                content = None
            if content and content.get("pid") == process.pid:
                return content
            time.sleep(0.05)
        self.fail("等待服务端点超时")

    def stop_process(self, process, crash=False):
        if process.poll() is None:
            if crash:
                process.kill()
            else:
                process.terminate()
        process.wait(timeout=10)
        process.communicate()

    def test_singleton_background_keepalive_three_clients_and_crash_recovery(self):
        first = self.start_process()
        first_endpoint = self.wait_ready(first)
        duplicate = self.start_process()
        duplicate.wait(timeout=10)
        self.assertEqual(duplicate.returncode, 2)
        _, duplicate_error = duplicate.communicate()
        self.assertEqual(duplicate_error.strip(), '{"ok": false, "error": "instance_already_running"}')
        self.assertEqual(self.wait_ready(first)["instance_id"], first_endpoint["instance_id"])
        self.assertIsNone(first.poll())

        asyncio.run(exercise_three_clients(first_endpoint["url"], self.project))
        self.assertIsNone(first.poll(), "客户端退出后后台服务不应退出")
        tasks = asyncio.run(read_tasks(first_endpoint["url"], self.project))
        self.assertEqual(tasks[0]["status"], "done")

        self.stop_process(first, crash=True)
        replacement = self.start_process()
        replacement_endpoint = self.wait_ready(replacement)
        self.assertNotEqual(replacement_endpoint["instance_id"], first_endpoint["instance_id"])
        self.assertNotEqual(replacement_endpoint["pid"], first_endpoint["pid"])
        tasks = asyncio.run(read_tasks(replacement_endpoint["url"], self.project))
        self.assertEqual(tasks[0]["status"], "done")
        self.assertEqual(tasks[0]["verification"], "三客户端单实例验证通过")
        self.stop_process(replacement)

    def test_installed_service_auto_updates_and_returns_on_new_version(self):
        self.exercise_update()
        if os.name == "posix":
            self.stop_process(self.processes[-1])
            self.assertFalse(self.endpoint_path.exists())
            self.assertFalse(list(self.state.glob("candidate-*")))

    def test_candidate_main_failure_keeps_original_process_and_installation(self):
        self.exercise_update(fail_start=True)

    def test_handoff_drains_old_requests_before_activating(self):
        from coordination.service_handoff import ServiceHandoff

        async def scenario():
            events = []
            release = asyncio.Event()

            async def old(scope, receive, send):
                events.append("started")
                await release.wait()
                events.append("finished")

            handoff = ServiceHandoff(old, lambda endpoint: events.append("published"), lambda: None)
            candidate = SimpleNamespace(active=False, endpoint={}, require_running=lambda: None, close=lambda: None)
            request = asyncio.create_task(handoff({"type": "http"}, None, None))
            await asyncio.sleep(0)
            switch = asyncio.create_task(handoff.activate(candidate, lambda: events.append("install") or True))
            await asyncio.sleep(0)
            self.assertFalse(handoff.accepting.is_set())
            self.assertEqual(events, ["started"])
            release.set()
            await asyncio.gather(request, switch)
            self.assertTrue(candidate.active)
            self.assertEqual(events, ["started", "finished", "install", "published"])
            await handoff.close()

        asyncio.run(scenario())

    def exercise_update(self, *, fail_start=False):
        home = self.base / "home"
        root = home / ".agents/skills/lucid-workflow"
        shutil.copytree(SCRIPTS, root / "scripts", ignore=shutil.ignore_patterns("__pycache__"))
        (root / "SKILL.md").write_text("test")
        # Only the release transport is faked, in both the original and replacement interpreters.
        with (root / "scripts/update_skill.py").open("a") as stream:
            stream.write("""
def registry_release(source):
    with (Path.home().parent / "lookups").open("a") as log:
        print(source, file=log)
    import time
    while not (Path.home().parent / "allow-download").exists():
        time.sleep(0.05)
    return dict(version="1.1.0", asset_url="fixture", release_url="fixture")
def download_package(url, directory):
    return Path.home().parent / "release.skill"
def skill_from_artifact(source, artifact, digest):
    return artifact
""")
        (root / "VERSION").write_text("1.1.0")
        entry = root / "scripts/coordination/service_process.py"
        original = entry.read_text()
        probe = ('    with (Path.home().parent / "started").open("a") as record:\n'
                 '        print(os.getpid(), file=record)\n')
        if fail_start:
            probe += '    raise RuntimeError("candidate main failed")\n'
        entry.write_text(original.replace("def main() -> int:\n", "def main() -> int:\n" + probe))
        with zipfile.ZipFile(self.base / "release.skill", "w") as bundle:
            for path in root.rglob("*"):
                if path.is_file():
                    bundle.write(path, path.relative_to(root.parent))
        entry.write_text(original)
        (root / "VERSION").write_text("1.0.0")
        local = home / ("AppData/Local" if os.name == "nt" else ".local/state")
        self.state = local / "agent-workflow/service"
        self.endpoint_path = self.state / "endpoint.json"
        env = dict(os.environ, HOME=str(home), USERPROFILE=str(home), LOCALAPPDATA=str(local),
                   PYTHONPATH=str(root / "scripts"), NO_PROXY="localhost", no_proxy="localhost",
                   HTTP_PROXY="http://127.0.0.1:1", http_proxy="http://127.0.0.1:1")
        env.pop("LUCID_WORKFLOW_NO_UPDATE", None)
        process = subprocess.Popen(
            [sys.executable, "-B", "-m", "coordination.service_process", "--state-dir", str(self.state)],
            env=env, cwd=self.base if os.name == "nt" else root / "scripts",
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        self.processes.append(process)
        before = self.wait_ready(process)
        self.assertEqual(before["service_version"], "1.0.0")
        # The old service must answer while the release lookup is blocked.
        asyncio.run(exercise_three_clients(before["url"], self.project))
        state = self.state / "update-state.json"

        async def keep_session():
            project = str(self.base.resolve())
            async with Client(before["url"]) as client:
                self.assertEqual(client.server_info.version, "1.0.0")
                (self.base / "allow-download").touch()
                deadline = time.monotonic() + 20
                while time.monotonic() < deadline:
                    self.assertIsNone(process.poll(), "the installed service exited before handoff")
                    if state.exists() and json.loads(state.read_text())["status"] in ("updated", "error"):
                        break
                    await asyncio.sleep(0.05)
                result = await client.call_tool("workflow.bootstrap_readonly", {
                    "project": project, "project_root": project, "session_id": "existing",
                })
                self.assertEqual(tool_data(result)["service_version"], "1.0.0" if fail_start else "1.1.0")
                self.assertEqual("update_notice" in tool_data(result), fail_start)

        asyncio.run(keep_session())
        log = self.state / "service.log"
        started = (self.base / "started").read_text().splitlines()
        self.assertEqual(len(started), 1)
        if fail_start:
            self.assertEqual(json.loads(state.read_text())["status"], "error")
            self.assertFalse(list(self.state.glob("candidate-*")))
            self.assertIn("candidate main failed", log.read_text())
            self.assertEqual(json.loads(self.endpoint_path.read_text()), before)
            self.assertEqual((root / "VERSION").read_text(), "1.0.0")
            self.assertEqual(asyncio.run(read_tasks(before["url"], self.project))[0]["status"], "done")
            self.assertFalse(list(root.parent.glob(".lucid-workflow.backup-*")))
            return
        self.assertEqual(json.loads(state.read_text())["status"], "updated",
                         log.read_text() if log.exists() else "restart timed out")
        after = json.loads(self.endpoint_path.read_text())
        self.assertEqual(after["url"], before["url"])
        self.assertEqual(after["pid"], before["pid"])
        self.assertEqual(after["worker_pid"], int(started[0]))
        self.assertNotEqual(before["instance_id"], after["instance_id"])
        self.assertEqual(after["service_version"], "1.1.0")
        self.assertEqual(asyncio.run(read_tasks(after["url"], self.project))[0]["status"], "done")

        async def open_sessions():
            project = str(self.base.resolve())
            for session in ("first", "second"):
                async with Client(after["url"]) as client:
                    result = await client.call_tool("workflow.bootstrap_readonly", {
                        "project": project, "project_root": project, "session_id": session,
                    })
                    self.assertEqual(tool_data(result)["service_version"], "1.1.0")
                    self.assertNotIn("update_notice", tool_data(result))

        asyncio.run(open_sessions())
        self.assertEqual((self.base / "lookups").read_text().splitlines(), ["pypi"])

    def test_simultaneous_start_creates_only_one_service(self):
        first = self.start_process()
        second = self.start_process()
        deadline = time.monotonic() + 15
        winner = None
        while time.monotonic() < deadline:
            try:
                content = json.loads(self.endpoint_path.read_text(encoding="utf-8"))
            except (FileNotFoundError, json.JSONDecodeError):
                content = None
            if content:
                candidate = next(
                    (process for process in (first, second) if process.pid == content.get("pid")),
                    None,
                )
                if candidate and candidate.poll() is None:
                    winner = candidate
            if winner and any(process.poll() is not None for process in (first, second) if process is not winner):
                break
            if first.poll() is not None and second.poll() is not None:
                self.fail("并发启动的两个服务都退出了")
            time.sleep(0.05)
        self.assertIsNotNone(winner, "并发启动没有产生唯一服务")
        loser = second if winner is first else first
        self.assertEqual(loser.wait(timeout=10), 2)
        loser.communicate()
        self.wait_ready(winner)
        asyncio.run(read_tasks(json.loads(self.endpoint_path.read_text())["url"], self.project))
        self.stop_process(winner)

    def test_runtime_errors_rotate_without_growing_startup_output(self):
        from coordination import service_process

        class ServerWithRuntimeErrors:
            def __init__(self, config):
                self.started = False
                self.servers = [SimpleNamespace(sockets=[SimpleNamespace(getsockname=lambda: ("127.0.0.1", 1))])]

            async def serve(self):
                self.started = True
                for _ in range(120):
                    logging.getLogger("uvicorn.error").error("runtime diagnostic %s", "x" * 10_000)
                logging.getLogger("mcp.server").error("MCP runtime diagnostic")

        startup = io.StringIO()
        try:
            with redirect_stderr(startup), patch.object(service_process.uvicorn, "Server", ServerWithRuntimeErrors):
                asyncio.run(service_process.serve(self.state))
        finally:
            logging.config.dictConfig(service_process.uvicorn.config.LOGGING_CONFIG)
        self.assertEqual(len(startup.getvalue()), 0)
        log = (self.state / "service.log").read_text()
        self.assertTrue("uvicorn.error" in log)
        self.assertTrue("MCP runtime diagnostic" in log)
        self.assertTrue((self.state / "service.log.1").is_file())
        self.assertLessEqual((self.state / "service.log.1").stat().st_size, 1024 * 1024)


if __name__ == "__main__":
    unittest.main()
