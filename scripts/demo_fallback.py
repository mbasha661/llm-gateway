#!/usr/bin/env python3
"""Prove the fallback by making it happen.

Every scenario below runs the real gateway (uvicorn, its own process) against
real HTTP servers, and prints what the client got, what the gateway logged and
what Prometheus would scrape. Nothing here is asserted from a mock.

Scenarios
  1. primary answers HTTP 503        -> the next provider serves the call
  2. primary refuses the connection  -> the next provider serves the call
  3. real Groq answers               -> Groq serves the call (needs GROQ_API_KEY)
  4. real Groq rejects the key (401) -> the next provider serves the call

Run:  python3 scripts/demo_fallback.py
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEMO_KEY = "demo-key"


class StubProvider:
    """A provider we can make fail on purpose."""

    def __init__(self, name: str, behavior: str = "ok") -> None:
        self.name = name
        self.behavior = behavior
        self.requests: list[dict] = []
        stub = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("content-length") or 0)
                raw = self.rfile.read(length)
                try:
                    payload = json.loads(raw or b"{}")
                except json.JSONDecodeError:
                    payload = {}
                stub.requests.append(payload)
                if stub.behavior == "ok":
                    model = payload.get("model", "stub")
                    self._send(200, {
                        "id": "chatcmpl-stub",
                        "object": "chat.completion",
                        "model": model,
                        "choices": [{
                            "index": 0,
                            "message": {
                                "role": "assistant",
                                "content": f"[{stub.name}] fallback answer for: "
                                           f"{payload['messages'][-1]['content']}",
                            },
                            "finish_reason": "stop",
                        }],
                        "usage": {"prompt_tokens": 12, "completion_tokens": 9, "total_tokens": 21},
                    })
                else:
                    status = int(stub.behavior)
                    self._send(status, {"error": {
                        "message": f"{stub.name} is down (simulated {status})",
                        "type": "provider_error",
                    }})

            def _send(self, status: int, payload: dict) -> None:
                data = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args) -> None:
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        self.port = self._server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}/v1"

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


def free_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


class Gateway:
    """The real gateway, as its own uvicorn process."""

    def __init__(self, config: dict, extra_env: dict | None = None) -> None:
        self.port = free_port()
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.config_path = Path(tempfile.mkdtemp()) / "config.json"
        self.config_path.write_text(json.dumps(config, indent=2))
        self.log_path = self.config_path.parent / "gateway.log"
        env = dict(os.environ)
        env["GATEWAY_CONFIG"] = str(self.config_path)
        env["PYTHONUNBUFFERED"] = "1"
        env.update(extra_env or {})
        self._log = open(self.log_path, "w")
        self._proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "gateway.main:create_app", "--factory",
             "--host", "127.0.0.1", "--port", str(self.port), "--log-level", "warning"],
            cwd=str(ROOT), env=env, stdout=self._log, stderr=subprocess.STDOUT,
        )

    def wait_ready(self, timeout: float = 25.0) -> None:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self._proc.poll() is not None:
                raise RuntimeError(f"gateway exited early:\n{self.log_text()}")
            try:
                with urllib.request.urlopen(f"{self.base_url}/healthz", timeout=1):
                    return
            except (urllib.error.URLError, ConnectionError):
                time.sleep(0.2)
        raise RuntimeError(f"gateway did not become ready:\n{self.log_text()}")

    def post_chat(self, body: dict, key: str = DEMO_KEY) -> tuple[int, dict, dict]:
        request = urllib.request.Request(
            f"{self.base_url}/v1/chat/completions",
            data=json.dumps(body).encode(),
            headers={"content-type": "application/json", "authorization": f"Bearer {key}"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=90) as response:
                return response.status, dict(response.headers), json.loads(response.read() or b"{}")
        except urllib.error.HTTPError as exc:
            return exc.code, dict(exc.headers), json.loads(exc.read() or b"{}")

    def metrics(self) -> str:
        with urllib.request.urlopen(f"{self.base_url}/metrics", timeout=10) as response:
            return response.read().decode()

    def log_text(self) -> str:
        self._log.flush()
        return self.log_path.read_text()

    def stop(self) -> None:
        self._proc.terminate()
        try:
            self._proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self._proc.kill()
        self._log.close()


def gateway_config(providers: list[dict]) -> dict:
    return {
        "providers": providers,
        "teams": [{"name": "demo", "api_key": DEMO_KEY, "requests_per_minute": 60}],
        "rate_limit": {"backend": "memory"},
    }


CHAT = {
    "model": "any-model-name-the-gateway-overrides",
    "messages": [{"role": "user", "content": "In one short sentence, what does a gateway do?"}],
}


def show(label: str, value: str) -> None:
    print(f"  {label:<9}: {value}")


def report_gateway_log(gateway: Gateway) -> None:
    print("  gateway log lines:")
    interesting = ("provider_attempt", "provider_failover", "request_complete", "request_failed")
    for line in gateway.log_text().splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if event.get("event") in interesting:
            print(f"    {json.dumps(event, sort_keys=True)}")


def report_metrics(gateway: Gateway, needles: tuple[str, ...]) -> None:
    print("  metrics:")
    for line in gateway.metrics().splitlines():
        if line.startswith("#") or not line.strip():
            continue
        if any(needle in line for needle in needles):
            print(f"    {line}")


def scenario(title: str, providers: list[dict], expect_provider: str,
             extra_env: dict | None = None, expect_reason: str | None = None) -> bool:
    print()
    print("=" * 78)
    print(title)
    print("=" * 78)
    gateway = Gateway(gateway_config(providers), extra_env=extra_env)
    try:
        gateway.wait_ready()
        started = time.time()
        status, headers, body = gateway.post_chat(CHAT)
        elapsed_ms = round((time.time() - started) * 1000, 1)
        answer = ""
        if "choices" in body:
            answer = body["choices"][0]["message"]["content"].replace("\n", " ")

        show("status", str(status))
        show("served by", headers.get("x-gateway-provider", "-"))
        show("attempts", headers.get("x-gateway-attempts", "-"))
        show("failovers", headers.get("x-gateway-failovers", "-"))
        show("chain", headers.get("x-gateway-chain", "-"))
        show("latency", f"{elapsed_ms} ms end to end")
        show("answer", (answer[:110] + "...") if len(answer) > 110 else answer)
        report_gateway_log(gateway)
        report_metrics(gateway, ("gateway_failovers_total", "gateway_provider_attempts_total",
                                 "gateway_requests_total"))
        ok = status == 200 and headers.get("x-gateway-provider") == expect_provider
        if expect_reason:
            ok = ok and expect_reason in headers.get("x-gateway-chain", "")
        print(f"  RESULT   : {'PASS' if ok else 'FAIL'} - expected the call served by {expect_provider!r}"
              + (f" after {expect_reason!r}" if expect_reason else ""))
        return ok
    finally:
        gateway.stop()


def main() -> int:
    results: list[tuple[str, bool]] = []

    failing = StubProvider("groq-simulated", behavior="503")
    healthy = StubProvider("ollama-local", behavior="ok")
    try:
        results.append(("primary returns HTTP 503", scenario(
            "SCENARIO 1 - the first provider answers HTTP 503",
            [
                {"name": "groq", "base_url": failing.base_url, "model": "openai/gpt-oss-20b",
                 "api_key_env": "DEMO_KEY_A", "timeout_seconds": 10},
                {"name": "ollama", "base_url": healthy.base_url, "model": "llama3.2",
                 "timeout_seconds": 30},
            ],
            expect_provider="ollama", expect_reason="groq(http_503)",
        )))

        results.append(("primary refuses the connection", scenario(
            "SCENARIO 2 - the first provider's host refuses the connection",
            [
                {"name": "groq", "base_url": f"http://127.0.0.1:{free_port()}/v1",
                 "model": "openai/gpt-oss-20b", "api_key_env": "DEMO_KEY_A", "timeout_seconds": 5},
                {"name": "ollama", "base_url": healthy.base_url, "model": "llama3.2",
                 "timeout_seconds": 30},
            ],
            expect_provider="ollama", expect_reason="groq(connect_error)",
        )))
    finally:
        failing.close()
        healthy.close()

    groq_key = os.environ.get("GROQ_API_KEY", "").strip()
    if not groq_key:
        print("\nGROQ_API_KEY is not set, so the two real-provider scenarios were skipped.")
        print("Set it and re-run to see a real Groq call and a real Groq rejection.")
    else:
        local = StubProvider("ollama-local", behavior="ok")
        try:
            results.append(("real Groq answers", scenario(
                "SCENARIO 3 - a real call to Groq, with the local provider as backup",
                [
                    {"name": "groq", "base_url": "https://api.groq.com/openai/v1",
                     "model": "openai/gpt-oss-20b", "api_key_env": "GROQ_API_KEY",
                     "timeout_seconds": 30},
                    {"name": "ollama", "base_url": local.base_url, "model": "llama3.2",
                     "timeout_seconds": 30},
                ],
                expect_provider="groq",
            )))

            results.append(("real Groq rejects the key", scenario(
                "SCENARIO 4 - Groq is given a bad key, so it answers HTTP 401",
                [
                    {"name": "groq", "base_url": "https://api.groq.com/openai/v1",
                     "model": "openai/gpt-oss-20b", "api_key_env": "GROQ_API_KEY_BAD",
                     "timeout_seconds": 30},
                    {"name": "ollama", "base_url": local.base_url, "model": "llama3.2",
                     "timeout_seconds": 30},
                ],
                expect_provider="ollama", expect_reason="groq(http_401)",
                extra_env={"GROQ_API_KEY_BAD": "gsk_deliberately_invalid_key_for_the_demo"},
            )))
        finally:
            local.close()

    print()
    print("=" * 78)
    passed = sum(1 for _, ok in results if ok)
    for name, ok in results:
        print(f"  {'PASS' if ok else 'FAIL'}  {name}")
    print(f"  {passed}/{len(results)} scenarios passed")
    print("=" * 78)
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
