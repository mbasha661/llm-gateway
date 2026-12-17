#!/usr/bin/env python3
"""Run the dashboard's PromQL against a real Prometheus scraping a real gateway.

    python3 scripts/verify_dashboard_queries.py --prometheus-bin /path/to/prometheus

This is the check that catches a panel which parses but returns nothing: it
starts three gateway instances on local stub providers, makes them fail over,
return a client error and exhaust the chain, scrapes them with Prometheus for
about a minute, then runs every expression in the provisioned dashboard through
the Prometheus query API and reports how many series came back.

It proves the metric names and label names in the dashboard match what the
gateway exposes, and that every query is valid PromQL for the current
Prometheus. It does not prove Grafana renders anything.

Needs: the gateway's own requirements installed, and a Prometheus binary
(`prometheus`, or pass --prometheus-bin; promtool comes in the same tarball).
Nothing is deployed; the processes are local and are stopped on exit.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DASHBOARD = os.path.join(REPO, "deploy/grafana/dashboards/llm-gateway.json")

OK_BODY = {
    "id": "chatcmpl-verify",
    "object": "chat.completion",
    "choices": [{"index": 0, "message": {"role": "assistant", "content": "hello"}}],
    "usage": {"prompt_tokens": 20, "completion_tokens": 22, "total_tokens": 42},
}


def start_stub(port: int, status: int, body: dict | None = None) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802 - http.server naming
            length = int(self.headers.get("content-length") or 0)
            self.rfile.read(length)
            payload = body if body is not None else {"error": {"message": f"stub {status}"}}
            data = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def http_get(url: str, data: bytes | None = None, headers: dict | None = None) -> tuple[int, bytes]:
    request = urllib.request.Request(url, data=data, headers=headers or {})
    with urllib.request.urlopen(request, timeout=20) as response:
        return response.status, response.read()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prometheus-bin", default=os.environ.get("PROMETHEUS_BIN", "prometheus"))
    parser.add_argument("--port-base", type=int, default=18080,
                        help="three consecutive ports from here for the gateway instances")
    parser.add_argument("--prometheus-port", type=int, default=19090)
    parser.add_argument("--seconds", type=float, default=55, help="how long to generate traffic")
    parser.add_argument("--out", help="write the table to this file as well as stdout")
    args = parser.parse_args()

    work = tempfile.mkdtemp(prefix="gateway-verify-")
    gateway_ports = [args.port_base, args.port_base + 1, args.port_base + 2]
    stubs = [start_stub(19099, 503), start_stub(19098, 200, OK_BODY),
             start_stub(19097, 400), start_stub(19096, 503)]

    def provider(name: str, port: int) -> dict:
        return {"name": name, "base_url": f"http://127.0.0.1:{port}/v1", "model": name,
                "timeout_seconds": 5}

    steady = {"name": "steady", "api_key": "steady-key", "requests_per_minute": 600}
    burst = {"name": "burst", "api_key": "burst-key", "requests_per_minute": 3}
    instances = [
        # 503 then 200: a real failover, and tokens from the serving provider
        ([provider("stub503", 19099), provider("stub200", 19098)], [steady, burst]),
        # 400 is not retried: requests_total{status="client_error"}
        ([provider("stub400", 19097), provider("stub200", 19098)], [steady]),
        # every provider fails: requests_total{status="upstream_unavailable"}
        ([provider("stub503a", 19099), provider("stub503b", 19096)], [steady]),
    ]

    procs: list[subprocess.Popen] = []
    logs: list[str] = []
    for port, (providers, teams) in zip(gateway_ports, instances):
        cfg = os.path.join(work, f"gateway-{port}.json")
        with open(cfg, "w") as fh:
            json.dump({"providers": providers, "teams": teams,
                       "rate_limit": {"backend": "memory", "redis_url": None,
                                      "namespace": "llm-gateway"}}, fh, indent=2)
        log = os.path.join(work, f"gateway-{port}.log")
        logs.append(log)
        procs.append(subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "gateway.main:create_app", "--factory",
             "--port", str(port), "--log-level", "warning"],
            cwd=REPO, env=dict(os.environ, GATEWAY_CONFIG=cfg, GATEWAY_LOG_LEVEL="WARNING"),
            stdout=open(log, "w"), stderr=subprocess.STDOUT))

    prom_cfg = os.path.join(work, "prometheus.yml")
    with open(prom_cfg, "w") as fh:
        fh.write("global:\n  scrape_interval: 2s\nscrape_configs:\n"
                 "  - job_name: llm-gateway\n    static_configs:\n      - targets:\n")
        for port in gateway_ports:
            fh.write(f'          - "127.0.0.1:{port}"\n')
    prom = subprocess.Popen(
        [args.prometheus_bin, "--config.file", prom_cfg,
         "--storage.tsdb.path", os.path.join(work, "data"),
         "--web.listen-address", f"127.0.0.1:{args.prometheus_port}",
         "--storage.tsdb.retention.time", "1h"],
        stdout=open(os.path.join(work, "prometheus.log"), "w"), stderr=subprocess.STDOUT)
    procs.append(prom)

    def shutdown() -> None:
        for proc in procs:
            if proc.poll() is None:
                proc.send_signal(signal.SIGTERM)
        for stub in stubs:
            stub.shutdown()

    try:
        ready = False
        for _ in range(120):
            try:
                if all(http_get(f"http://127.0.0.1:{p}/healthz")[0] == 200 for p in gateway_ports) \
                        and http_get(f"http://127.0.0.1:{args.prometheus_port}/-/ready")[0] == 200:
                    ready = True
                    break
            except Exception:
                pass
            time.sleep(0.5)
        if not ready:
            print("gateway instances or Prometheus did not come up; see", logs[0])
            print(open(logs[0]).read()[-2000:])
            return 1
        print("three gateway instances and Prometheus are up; generating traffic")

        body = json.dumps({"messages": [{"role": "user", "content": "hi"}]}).encode()
        codes: dict[str, int] = {}

        def chat(port: int, key: str) -> int | str:
            try:
                return http_get(f"http://127.0.0.1:{port}/v1/chat/completions", body,
                                {"authorization": f"Bearer {key}",
                                 "content-type": "application/json"})[0]
            except urllib.error.HTTPError as exc:
                return exc.code
            except Exception as exc:  # noqa: BLE001 - reported, not raised
                return f"error {exc}"

        deadline = time.time() + args.seconds
        while time.time() < deadline:
            for port in gateway_ports:
                code = chat(port, "steady-key")
                codes[f"{port} steady {code}"] = codes.get(f"{port} steady {code}", 0) + 1
            # keep pushing the small-bucket team so the rate-limited counter moves
            code = chat(gateway_ports[0], "burst-key")
            codes[f"{gateway_ports[0]} burst {code}"] = codes.get(f"{gateway_ports[0]} burst {code}", 0) + 1
            time.sleep(0.6)
        print("responses:", ", ".join(f"{k} x{v}" for k, v in sorted(codes.items())))
        time.sleep(5)  # one more scrape after the traffic stops

        dashboard = json.load(open(DASHBOARD))
        lines = []
        failures = 0
        header = f"{'id':<4} {'panel':<42} {'query':<7} {'series':<7} sample values"
        lines.append(header)
        for panel in dashboard["panels"]:
            if panel["type"] == "row":
                continue
            for target in panel.get("targets", []):
                expr = target["expr"].replace("$__rate_interval", "1m").replace("$__range", "1h")
                url = (f"http://127.0.0.1:{args.prometheus_port}/api/v1/query?query="
                       + urllib.parse.quote(expr))
                with urllib.request.urlopen(url, timeout=20) as response:
                    result = json.load(response)
                ok = result.get("status") == "success"
                data = result.get("data", {}).get("result", []) if ok else []
                values = [s["value"][1] for s in data[:3] if s.get("value")]
                state = "ok" if ok and data else ("EMPTY" if ok else "ERROR")
                if state != "ok":
                    failures += 1
                lines.append(f"{panel['id']:<4} {panel['title'][:42]:<42} {state:<7} "
                             f"{len(data):<7} {values}")
        version = subprocess.run([args.prometheus_bin, "--version"], capture_output=True,
                                 text=True).stdout.strip().splitlines()[0]
        header_note = (f"# {os.path.basename(__file__)} on {time.strftime('%Y-%m-%d %H:%M %Z')}; "
                       f"{version}; three local gateway instances on ports {gateway_ports[0]}-"
                       f"{gateway_ports[-1]}, {args.seconds:.0f}s of traffic")
        text = header_note + "\n" + "\n".join(lines)
        print()
        print(text)

        report = ("result: all %d panel queries returned data" % (len(lines) - 1) if failures == 0
                  else "result: %d panel queries returned nothing" % failures)
        print()
        print(report)
        if args.out:
            with open(args.out, "w") as fh:
                fh.write(text + "\n\n" + report + "\n")
        return 0 if failures == 0 else 1
    finally:
        shutdown()


if __name__ == "__main__":
    raise SystemExit(main())
