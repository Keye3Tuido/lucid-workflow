"""Experimental single-instance MCP background service."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
import tempfile
import threading
import uuid
from logging.handlers import RotatingFileHandler
from pathlib import Path

import uvicorn

from .mcp_server import create_server
from .startup_update import StartupUpdate
from .service_handoff import ServiceHandoff


class InstanceAlreadyRunning(RuntimeError):
    pass


class SingletonLock:
    def __init__(self, path: Path):
        self.path = path
        self.handle = None

    def acquire(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = self.path.open("a+b")
        try:
            if os.name == "nt":
                import msvcrt

                handle.seek(0)
                if handle.read(1) == b"":
                    handle.write(b"\0")
                    handle.flush()
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            handle.close()
            raise InstanceAlreadyRunning("instance_already_running") from exc
        self.handle = handle

    def release(self) -> None:
        if self.handle is None:
            return
        handle = self.handle
        self.handle = None
        if os.name == "nt":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        handle.close()


def publish_endpoint(path: Path, content: dict) -> None:
    temporary_name = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=".endpoint-",
            suffix=".tmp",
            delete=False,
        ) as temporary:
            temporary_name = temporary.name
            json.dump(content, temporary, ensure_ascii=False)
            temporary.flush()
            os.fsync(temporary.fileno())
        os.replace(temporary_name, path)
        temporary_name = None
    finally:
        if temporary_name is not None:
            Path(temporary_name).unlink(missing_ok=True)


def remove_own_endpoint(path: Path, instance_id: str) -> None:
    try:
        content = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return
    if content.get("instance_id") == instance_id:
        path.unlink(missing_ok=True)


async def serve(state_directory: Path, worker_data: Path | None = None) -> None:
    lock = SingletonLock(state_directory / "service.lock")
    lock.acquire()
    instance_id = uuid.uuid4().hex
    endpoint_path = state_directory / "endpoint.json"
    server_task = None
    worker_watch = None
    handler = None
    previous_logging = []
    updater = StartupUpdate(state_directory, Path(__file__).resolve().parents[2])
    handoff = None
    try:
        handler = RotatingFileHandler(
            (worker_data or state_directory) / "service.log",
            maxBytes=1024 * 1024, backupCount=3, encoding="utf-8", delay=True,
        )
        handler.setLevel(logging.ERROR)
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
        mcp = create_server((worker_data or state_directory) / "coordination.sqlite",
                            update_notice=lambda: updater.notice)
        app = mcp.streamable_http_app(json_response=True, stateless_http=True)

        async def watch_worker():
            while not handoff.closing:
                if handoff.worker.process.poll() is not None:
                    logging.getLogger("mcp").error("已接管的 MCP 进程意外退出，停止对外服务")
                    http_server.should_exit = True
                    return
                await asyncio.sleep(0.5)

        def publish_worker(endpoint: dict) -> None:
            nonlocal instance_id, worker_watch
            publish_endpoint(endpoint_path, {**endpoint, "url": public_url, "pid": os.getpid(),
                                             "worker_pid": endpoint["pid"]})
            instance_id = endpoint["instance_id"]
            worker_watch = asyncio.create_task(watch_worker())

        if worker_data is None:
            handoff = ServiceHandoff(app, publish_worker, lambda: remove_own_endpoint(endpoint_path, instance_id))
        config = uvicorn.Config(
            handoff or app,
            host="127.0.0.1",
            port=0,
            log_level="error",
            access_log=False,
        )
        for name in ("uvicorn", "mcp"):
            logger = logging.getLogger(name)
            previous_logging.append((logger, logger.handlers, logger.propagate, logger.level))
            logger.handlers = [handler]
            logger.propagate = False
            logger.setLevel(logging.ERROR)
        http_server = uvicorn.Server(config)
        server_task = asyncio.create_task(http_server.serve())
        for _ in range(100):
            if http_server.started:
                break
            if server_task.done():
                exception = server_task.exception()
                raise exception or RuntimeError("service exited before startup")
            await asyncio.sleep(0.05)
        if not http_server.started:
            raise TimeoutError("service startup timed out")
        socket = http_server.servers[0].sockets[0]
        public_url = f"http://127.0.0.1:{socket.getsockname()[1]}/mcp"
        publish_endpoint(
            endpoint_path,
            {
                "url": public_url,
                "pid": os.getpid(),
                "instance_id": instance_id,
                "protocol_version": "2026-07-28",
                "service_version": mcp.version,
            },
        )

        loop = asyncio.get_running_loop()
        if handoff is not None:
            def activate(candidate, install):
                asyncio.run_coroutine_threadsafe(handoff.activate(candidate, install), loop).result()

            updater.start(activate)
        else:
            def watch_supervisor():
                os.read(0, 1)
                if not loop.is_closed():
                    loop.call_soon_threadsafe(setattr, http_server, "should_exit", True)

            threading.Thread(target=watch_supervisor, daemon=True).start()
        await server_task
    finally:
        updater.close()
        if worker_watch is not None:
            worker_watch.cancel()
        if handoff is not None:
            await handoff.close()
        if server_task is not None and not server_task.done():
            server_task.cancel()
            try:
                await server_task
            except asyncio.CancelledError:
                pass
        if handler is not None:
            for logger, handlers, propagate, level in previous_logging:
                logger.handlers = handlers
                logger.propagate = propagate
                logger.setLevel(level)
            handler.close()
        remove_own_endpoint(endpoint_path, instance_id)
        lock.release()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", required=True, type=Path)
    parser.add_argument("--worker-data", type=Path, help=argparse.SUPPRESS)
    arguments = parser.parse_args()
    # Health checks for the restarted service must stay on the loopback interface.
    bypass = os.environ.get("no_proxy", os.environ.get("NO_PROXY", ""))
    if "127.0.0.1" not in bypass.split(","):
        os.environ["no_proxy"] = os.environ["NO_PROXY"] = ",".join(filter(None, (bypass, "127.0.0.1")))
    try:
        state = arguments.state_dir.resolve()
        asyncio.run(serve(state, arguments.worker_data))
    except InstanceAlreadyRunning:
        print(json.dumps({"ok": False, "error": "instance_already_running"}), file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
