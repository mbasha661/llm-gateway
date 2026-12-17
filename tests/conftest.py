"""Test fixtures: real HTTP stub providers, so failover is tested over sockets."""

from __future__ import annotations

import json
import os
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

os.environ.setdefault("GATEWAY_LOG_LEVEL", "CRITICAL")


def _respond(handler: BaseHTTPRequestHandler, status: int, payload: dict) -> None:
    data = json.dumps(payload).encode()
    handler.send_response(status)
    handler.send_header("content-type", "application/json")
    handler.send_header("content-length", str(len(data)))
    handler.end_headers()
    handler.wfile.write(data)


class StubProvider:
    """An OpenAI-compatible provider that can behave well or badly on purpose."""

    def __init__(
        self,
        behavior: str = "ok",
        delay: float = 0.0,
        content: str = "hello from the stub",
        usage: dict | None = None,
    ) -> None:
        self.behavior = behavior
        self.delay = delay
        self.content = content
        self.usage = usage if usage is not None else {
            "prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18
        }
        self.requests: list[dict] = []
        stub = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self) -> None:  # noqa: N802 - http.server API
                length = int(self.headers.get("content-length") or 0)
                raw = self.rfile.read(length)
                try:
                    payload = json.loads(raw or b"{}")
                except json.JSONDecodeError:
                    payload = {}
                stub.requests.append(
                    {"path": self.path, "payload": payload, "headers": dict(self.headers)}
                )
                if stub.delay:
                    time.sleep(stub.delay)
                if stub.behavior == "ok":
                    _respond(self, 200, {
                        "id": "chatcmpl-stub",
                        "object": "chat.completion",
                        "model": payload.get("model", "stub"),
                        "choices": [{
                            "index": 0,
                            "message": {"role": "assistant", "content": stub.content},
                            "finish_reason": "stop",
                        }],
                        "usage": stub.usage,
                    })
                else:
                    status = int(stub.behavior)
                    _respond(self, status, {
                        "error": {"message": f"simulated {status}", "type": "provider_error"}
                    })

            def log_message(self, *args) -> None:  # keep test output clean
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        self.base_url = f"http://127.0.0.1:{self._server.server_address[1]}/v1"

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


@pytest.fixture
def stub():
    created: list[StubProvider] = []

    def make(behavior: str = "ok", delay: float = 0.0, **kwargs) -> StubProvider:
        server = StubProvider(behavior=behavior, delay=delay, **kwargs)
        created.append(server)
        return server

    yield make
    for server in created:
        server.close()


@pytest.fixture
def dead_url() -> str:
    """A URL where nothing is listening: a real connection-refused."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return f"http://127.0.0.1:{port}/v1"
