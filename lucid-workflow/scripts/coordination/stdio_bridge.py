"""Connect a stdio host to the user's singleton without pinning its dynamic port."""

from __future__ import annotations

import json
import sys
from http.client import HTTPConnection, HTTPException
from pathlib import Path

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from coordination.service_control import configure_loopback, ensure, load_endpoint, local_port


def forward(state: Path, payload: bytes, headers: dict) -> dict | None:
    # No redirects, environment proxies or automatic retries of mutating calls.
    port = local_port(load_endpoint(state)["url"])
    connection = HTTPConnection("127.0.0.1", port, timeout=60)
    try:
        connection.request("POST", "/mcp", payload, headers)
        response = connection.getresponse()
        if response.status in (202, 204):
            return None
        if response.status != 200:
            raise ValueError(f"Lucid HTTP {response.status}")
        return json.load(response)
    finally:
        connection.close()


def main(state: Path) -> None:
    configure_loopback()
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    for line in sys.stdin.buffer:
        message = None
        try:
            message = json.loads(line)
            if not isinstance(message, dict):
                continue
            if message.get("method") == "initialize":
                if (state / "endpoint.json").exists():
                    local_port(load_endpoint(state)["url"])
                ensure(state)
            reply = forward(state, line, headers)
            if message.get("method") == "initialize" and reply and "result" in reply:
                headers["MCP-Protocol-Version"] = reply["result"]["protocolVersion"]
        except (ValueError, OSError, KeyError, HTTPException, RuntimeError) as exc:
            if not isinstance(message, dict) or "id" not in message:
                continue
            reply = {"jsonrpc": "2.0", "id": message["id"],
                     "error": {"code": -32603, "message": f"Lucid transport: {exc}"}}
        if reply is not None and "id" in message:
            print(json.dumps(reply), flush=True)


if __name__ == "__main__":
    main(Path(sys.argv[1]).resolve())
