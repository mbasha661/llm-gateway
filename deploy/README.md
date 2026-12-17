# Dashboard as code: Prometheus + Grafana for the gateway

Everything in this folder is a file, not a screenshot. Nothing here has been
deployed anywhere, and no Grafana has rendered these panels yet; the section at
the bottom says exactly what was checked and what was not.

```
deploy/
  docker-compose.yml                     Prometheus + Grafana, dashboard provisioned
  prometheus.yml                         scrape config for the gateway's /metrics
  grafana/provisioning/datasources/      Prometheus data source, fixed uid "prometheus"
  grafana/provisioning/dashboards/       dashboard provider: loads every JSON in the folder
  grafana/dashboards/llm-gateway.json    the dashboard, uid "llm-gateway"
```

## Run it

```bash
# 1. the gateway, on the host (see the README one level up)
uvicorn gateway.main:create_app --factory --port 8080

# 2. Prometheus and Grafana
cd deploy
GRAFANA_ADMIN_PASSWORD='pick-something' docker compose up -d
```

Grafana: <http://localhost:3000> (user `admin`), dashboard **LLM Gateway** in the
**LLM Gateway** folder, Prometheus already wired as the default data source. There
is no import step: the provider in `grafana/provisioning/dashboards/llm-gateway.yml`
loads the JSON from the mounted folder at startup and every 30 seconds after that.

Prometheus: <http://localhost:9090/targets> for scrape health, `/graph` for ad-hoc
PromQL.

The gateway is **not** a compose service. There is no Dockerfile in this repo, so
Prometheus scrapes the gateway running on the host at `host.docker.internal:8080`.
The `extra_hosts` entry in the compose file maps that name to the host gateway so
it works on Linux too, not just Docker Desktop. If you run Prometheus directly on
the host instead, change the target in `prometheus.yml` to `localhost:8080`.

To reload the Prometheus config without a restart (the compose file passes
`--web.enable-lifecycle`):

```bash
curl -X POST http://localhost:9090/-/reload
```

## The dashboard

Nineteen panels in five rows. Every one is a query over metrics the gateway
already exports; there are no recording rules, no exporters and no invented
metric names.

| Row | Panels | Built on |
|---|---|---|
| Overview | Gateway scraped, requests/sec, failovers/min, failovers per request, p95 upstream latency, rate limited/min | `up{job="llm-gateway"}`, `gateway_requests_total`, `gateway_failovers_total`, `gateway_provider_latency_seconds_bucket`, `gateway_rate_limited_total` |
| Fallback | Failovers by reason, failovers by route, failover counts in the selected range, provider attempts by outcome | `gateway_failovers_total` (`from_provider`, `to_provider`, `reason`), `gateway_provider_attempts_total` (`provider`, `outcome`) |
| Latency | p50/p95/p99 per provider, latency bucket counts, average latency per provider | `gateway_provider_latency_seconds` (histogram: `_bucket`, `_sum`, `_count`) |
| Traffic and limits | Requests by status, requests by serving provider, rate-limited requests by kind, upstream tokens per second | `gateway_requests_total` (`team`, `provider`, `status`), `gateway_rate_limited_total` (`team`, `kind`), `gateway_tokens_total` (`team`, `provider`) |
| Configuration | Configured provider chain, build info | `gateway_upstreams_configured` (`provider`, `position`), `gateway_info` (`version`) |

The two that answer "did the fallback work" are **Failovers by reason** (which
failure moved the call: `http_503`, `connect_error`, `timeout`, ...) and
**Provider attempts by outcome** (the failed attempt and the successful one in
the same request, per provider).

Label values the panels rely on come straight from `gateway/upstream.py` and
`gateway/main.py`: `reason`/`outcome` are `ok`, `timeout`, `connect_timeout`,
`connect_error`, `bad_response` or `http_<code>`; `status` is `ok`,
`client_error` or `upstream_unavailable`; `provider` is `none` on the last one.

The dashboard has one template variable, `datasource` (type: data source,
`prometheus`), and every panel reads its data source from it. So the JSON works
against any Prometheus you point it at, not only the one in the compose file.
`schemaVersion` is 39; newer Grafana versions migrate it forward on load.

## Check it yourself

```bash
# structure, metric names and label names, YAML wiring - no services needed
python3 scripts/check_dashboard.py

# the PromQL, against a real Prometheus scraping real gateway instances
python3 scripts/verify_dashboard_queries.py --prometheus-bin /path/to/prometheus
```

`check_dashboard.py` reads `gateway/metrics.py`, so if a metric or label is
renamed in the gateway and the dashboard is not updated, the check fails. That is
the point: a dashboard over invented names renders empty panels and nobody
notices until they need it.

`verify_dashboard_queries.py` starts three gateway instances on local stub
providers (one that fails over 503 -> 200, one that returns a non-retryable 400,
one where every provider fails), pushes traffic through them, runs Prometheus
over them, and executes every dashboard expression through the Prometheus query
API. It needs the gateway's requirements installed plus a Prometheus binary;
promtool ships in the same tarball.

## What was verified, and what was not

Verified, in the environment where this was written:

- `python3 scripts/check_dashboard.py` passes: the dashboard JSON parses, panel
  ids are unique, nothing overlaps the 24-column grid, every panel has a target
  with a refId, and every metric name and label in every expression is declared
  in `gateway/metrics.py` (8 of the gateway's 8 metrics are used).
- `promtool check config deploy/prometheus.yml` (promtool 3.17.0) reports
  `SUCCESS: deploy/prometheus.yml is valid prometheus config file syntax`.
- All four YAML files parse, the compose mounts resolve to files in this repo, the
  dashboard provider path matches the Grafana mount, and the data source URL
  points at the compose `prometheus` service.
- Every panel query ran against Prometheus 3.17.0 scraping three real gateway
  instances: all 21 target expressions (19 panels, one with three targets)
  returned series, including non-zero failover, client-error, all-providers-failed,
  rate-limit and token series. Output:
  [`../evidence/dashboard-queries.txt`](../evidence/dashboard-queries.txt).
- The image tags exist on Docker Hub: `prom/prometheus:v3.17.0` and
  `grafana/grafana:13.3.3`.

Not verified:

- **Grafana has never rendered this dashboard.** Grafana was not available where
  this was built, so panel layout, units, colours and the `datasource` variable are
  as reviewed by eye in the JSON, not as seen on screen. There is no screenshot,
  because taking one would have meant running Grafana, which did not happen.
- **`docker compose up` was not run.** Docker was not available. The compose file
  is validated as YAML and reviewed against the compose schema by hand, not
  started.
- **Prometheus here scraped `127.0.0.1`, not `host.docker.internal`.** The query
  check used a local scrape target on the same ports; the container-to-host hop
  itself is untested.
