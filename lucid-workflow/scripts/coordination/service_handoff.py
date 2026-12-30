"""Keep the public MCP listener live during a single startup update."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Callable

from .service_control import load_endpoint, verify


class Candidate:
    """Own the staged code and process until the public listener takes ownership."""

    def __init__(self, state: Path):
        self.state = state
        self._directory = tempfile.TemporaryDirectory(prefix="candidate-", dir=state)
        self.directory = Path(self._directory.name)
        self.process: subprocess.Popen | None = None
        self.endpoint: dict = {}
        self.active = False

    def start(self, version: str) -> None:
        scripts = self.directory / "lucid-workflow" / "scripts"
        private = self.directory / "runtime"
        log = self.directory / "startup.log"
        with log.open("wb") as output:
            self.process = subprocess.Popen(
                [sys.executable, "-B", "-m", "coordination.service_process",
                 "--state-dir", str(private), "--worker-data", str(self.state)],
                cwd=self.directory, stdin=subprocess.PIPE, stdout=output, stderr=output,
                env={**os.environ, "PYTHONPATH": str(scripts), "LUCID_WORKFLOW_NO_UPDATE": "1"},
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        try:
            asyncio.run(asyncio.wait_for(self._probe(private, version), timeout=30))
        except Exception as exc:
            with log.open("rb") as stream:
                stream.seek(max(0, log.stat().st_size - 2048))
                detail = stream.read().decode(errors="replace").strip()
            raise RuntimeError(f"候选 MCP 启动验证失败: {detail or type(exc).__name__}") from exc

    async def _probe(self, private: Path, version: str) -> None:
        while not (private / "endpoint.json").exists():
            self.require_running()
            await asyncio.sleep(0.05)
        endpoint = load_endpoint(private)
        address = endpoint["url"]
        port = address.removeprefix("http://127.0.0.1:").removesuffix("/mcp")
        if (endpoint["pid"] != self.process.pid or endpoint["service_version"].removeprefix("v") != version
                or not port.isdecimal() or address != f"http://127.0.0.1:{port}/mcp"):
            raise ValueError("候选 MCP 实例或版本不匹配")
        self.endpoint = await verify(endpoint)
        self.require_running()

    def require_running(self) -> None:
        if self.process is None or self.process.poll() is not None:
            raise RuntimeError("候选 MCP 已退出")

    def close(self) -> None:
        process = self.process
        if process is not None:
            # EOF also stops the worker if its supervisor is killed.
            process.stdin.close()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
        self._directory.cleanup()


class ServiceHandoff:
    """Route each HTTP request exactly once, preserving the host's URL and PID."""

    def __init__(self, app, publish: Callable[[dict], None], unpublish: Callable[[], None]):
        self.app = app
        self.publish = publish
        self.unpublish = unpublish
        self.worker: Candidate | None = None
        self.client = None
        self.pending = 0
        self.idle = asyncio.Event()
        self.idle.set()
        self.accepting = asyncio.Event()
        self.accepting.set()
        self.closing = False

    async def activate(self, candidate: Candidate, install: Callable[[], bool]) -> None:
        import httpx2

        if self.closing:
            return
        # Keep new requests queued only during the final drain and switch.
        self.accepting.clear()
        try:
            await asyncio.wait_for(self.idle.wait(), timeout=30)
            if self.closing:
                return
            candidate.require_running()
            client = httpx2.AsyncClient(trust_env=False, timeout=None)
            try:
                if not install():
                    return
                self.publish(candidate.endpoint)
                self.worker = candidate
                self.client = client
                candidate.active = True
            finally:
                if not candidate.active:
                    await client.aclose()
        finally:
            self.accepting.set()

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            async def lifecycle():
                event = await receive()
                if event["type"] == "lifespan.shutdown":
                    # Finish before the app acknowledges shutdown. Uvicorn can
                    # re-raise SIGTERM as soon as it sees that acknowledgement.
                    await self.close()
                return event

            return await self.app(scope, lifecycle, send)
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        await self.accepting.wait()
        if self.worker is None:
            self.pending += 1
            self.idle.clear()
            try:
                return await self.app(scope, receive, send)
            finally:
                self.pending -= 1
                if not self.pending:
                    self.idle.set()
        # Only the private loopback destination is trusted, never a client-supplied URL.
        self.worker.require_running()
        url = self.worker.endpoint["url"].removesuffix("/mcp") + scope["raw_path"].decode("ascii")
        if scope["query_string"]:
            url += "?" + scope["query_string"].decode("ascii")
        body = bytearray()
        while True:
            event = await receive()
            if event["type"] == "http.disconnect":
                return
            body.extend(event.get("body", b""))
            if not event.get("more_body"):
                break
        headers = [(k, v) for k, v in scope["headers"] if k not in (b"connection", b"transfer-encoding")]
        async with self.client.stream(scope["method"], url, headers=headers, content=bytes(body)) as response:
            headers = [(k.lower(), v) for k, v in response.headers.raw
                       if k.lower() not in (b"connection", b"transfer-encoding", b"server", b"date")]
            await send({"type": "http.response.start", "status": response.status_code, "headers": headers})
            async for chunk in response.aiter_raw():
                await send({"type": "http.response.body", "body": chunk, "more_body": True})
            await send({"type": "http.response.body", "body": b""})

    async def close(self) -> None:
        if self.closing:
            return
        self.closing = True
        self.unpublish()
        if self.worker is not None:
            await self.client.aclose()
            await asyncio.to_thread(self.worker.close)
