# LLM gateway with real provider fallback

One proxy every model call runs through. Providers are tried in a fixed order, and when one fails the call is served by the next one. The failover is not a claim: it shows up in the response headers, the JSON logs and the Prometheus metrics, and `scripts/demo_fallback.py` makes it happen against a running gateway.

Python, FastAPI, httpx, Prometheus. Groq and Ollama out of the box, any OpenAI-compatible endpoint by config.

## What this actually does

| | |
|---|---|
| OpenAI-compatible endpoint | `POST /v1/chat/completions`, plus `/v1/models`, `/healthz`, `/metrics` |
| Ordered provider chain | Tried in config order; the first provider that answers wins |
| Real failover | Connection refused, timeout, HTTP 429/5xx and provider auth failures move to the next provider |
| Failover visibility | `x-gateway-provider`, `x-gateway-attempts`, `x-gateway-failovers`, `x-gateway-chain` headers; `provider_failover` log line; `gateway_failovers_total` metric |
| Rate limiting | Token bucket per team API key: burst of `requests_per_minute`, refilled at that rate per minute |
| Budgets | Optional daily request and daily token ceilings per team |
| Two rate-limit backends | In-process memory (default, no Redis needed) or Redis, shared across replicas |
| Observability | Prometheus text metrics, structured JSON logs with a request id on every line |
| Dashboard | Provisioned Grafana dashboard over those metrics, plus a Prometheus scrape config and a compose file for both, in `deploy/` |
| Tests | 32 tests, including failover over real sockets |

## What is not built

Stated plainly, because a portfolio project that overstates itself is worse than a small one that does not.

- **No OpenTelemetry tracing.** Metrics and logs only. No spans, no collector.
- **No streaming.** `stream: true` is refused with a 400 and a message that says so. Proxying SSE is a different design (failover mid-stream is not safe to fake) and it is not here.
- **No retry inside a provider.** One attempt per provider per request. A failure moves on to the next provider; it does not retry the same one.
- **No persistence with the memory backend.** Daily counters reset when the process restarts. Use the Redis backend if that matters.
- **No admin API, no key issuing, no UI.** Teams and keys live in the config file.
- **Not deployed anywhere.** It runs locally; nothing is hosted.
- **The Grafana dashboard has never been rendered.** The dashboard JSON, the scrape config and the compose file are in `deploy/` and are checked as described there, but Grafana was not available here, so no one has seen these panels on screen. There is no screenshot.
- **The Prometheus + Grafana stack has not been started.** No Docker in the environment this was built in. The files are validated, not run.
- **No Docker image in this repo.** Docker was not available in the environment where this was built, so no Dockerfile was added unbuilt and untested.

## Quickstart

No Redis, no paid API key needed to start it.

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
cp config.example.json config.json          # then edit it
export GROQ_API_KEY=...                     # only if you keep the Groq provider

uvicorn gateway.main:create_app --factory --port 8080
```

```bash
curl -s -D - http://localhost:8080/v1/chat/completions \
  -H 'authorization: Bearer change-me-demo-key' \
  -H 'content-type: application/json' \
  -d '{"messages":[{"role":"user","content":"Say hello in one word."}]}'
```

The response headers tell you who served it:

```
x-gateway-provider: groq
x-gateway-attempts: 1
x-gateway-failovers: 0
x-gateway-chain: groq(ok)
x-request-id: 5f0c1e...
```

With Ollama running locally (`ollama serve`, `ollama pull llama3.2`), the example config's second provider points at `http://localhost:11434/v1`. Stop Ollama and Groq serves the call; break the Groq key and Ollama serves it.

## How failover decides

A provider is abandoned for this request when it:

- refuses the connection, or the connection times out (`connect_error`, `connect_timeout`)
- does not answer within `timeout_seconds` (`timeout`)
- answers `401`, `402`, `403`, `408`, `409`, `425`, `429`, `500`, `502`, `503` or `504` (`http_<code>`)
- answers 2xx with a body that is not JSON (`bad_response`)

A provider is **not** retried when it rejects the request itself with another 4xx (`400`, `404`, `422`). That error is returned to the caller with `gateway.not_retried: true`, because replaying a malformed request against another provider only hides the real problem.

If every provider fails, the caller gets `502` with `error.type = upstream_unavailable` and the full attempt trail:

```json
{
  "error": {
    "type": "upstream_unavailable",
    "message": "every configured provider failed for this request",
    "attempts": [
      {"provider": "groq", "outcome": "http_503", "status_code": 503, "latency_ms": 12.4},
      {"provider": "ollama", "outcome": "connect_error", "status_code": null, "latency_ms": 3.1}
    ]
  }
}
```

## Configuration

`config.json` (path overridable with `GATEWAY_CONFIG`):

```json
{
  "providers": [
    {
      "name": "groq",
      "base_url": "https://api.groq.com/openai/v1",
      "model": "openai/gpt-oss-20b",
      "api_key_env": "GROQ_API_KEY",
      "timeout_seconds": 15
    },
    {
      "name": "ollama",
      "base_url": "http://localhost:11434/v1",
      "model": "llama3.2",
      "timeout_seconds": 60
    }
  ],
  "teams": [
    {
      "name": "demo",
      "api_key": "change-me-demo-key",
      "requests_per_minute": 30,
      "daily_request_budget": 500,
      "daily_token_budget": 200000
    }
  ],
  "rate_limit": {"backend": "memory", "redis_url": null}
}
```

- **Order is the failover order.** The first entry is the primary.
- **`model` on a provider overrides the model in the request.** That is what makes one chain out of different providers: the caller asks for "whatever", each provider answers with the model it can run. Omit `model` to pass the caller's model through.
- **Keys come from the environment** (`api_key_env`), never from `config.json`. `config.json` is gitignored.
- **No `teams` means open dev mode**: no key required, no limits. Fine on a laptop, wrong in front of anything real.
- `daily_request_budget` and `daily_token_budget` are optional; omit them for a rate limit with no daily ceiling.

## Rate limiting

A token bucket per team API key. The bucket holds `requests_per_minute` tokens and refills at `requests_per_minute / 60` tokens per second, so a team can burst its per-minute allowance and then settles at the sustained rate. Over the limit:

```
HTTP/1.1 429 Too Many Requests
retry-after: 1
x-ratelimit-limit: 30
x-ratelimit-remaining: 0
x-ratelimit-backend: memory

{"error": {"type": "rate_limit_error", "code": "request_rate", "message": "limit of 30 reached for team demo; retry in 1s"}}
```

`code` is `request_rate`, `daily_requests` or `daily_tokens`, so a dashboard can tell a burst limit from a spent budget.

**Backends.** `"memory"` is the default and needs nothing installed. `"redis"` holds the same bucket in Redis so several replicas share one limit; it needs `pip install redis` and a reachable `redis_url`, and the gateway refuses to start with a clear error if either is missing rather than silently dropping the limit. Token counting for the daily budget reads `usage.total_tokens` from the provider's response.

## Metrics

| Metric | Type | Labels |
|---|---|---|
| `gateway_requests_total` | counter | `team`, `provider`, `status` |
| `gateway_provider_attempts_total` | counter | `provider`, `outcome` |
| `gateway_failovers_total` | counter | `from_provider`, `to_provider`, `reason` |
| `gateway_provider_latency_seconds` | histogram | `provider` |
| `gateway_rate_limited_total` | counter | `team`, `kind` |
| `gateway_tokens_total` | counter | `team`, `provider` |
| `gateway_upstreams_configured` | gauge | `provider`, `position` |
| `gateway_info` | gauge | `version` |

The two gauges are set at startup, so a scrape is never empty and the chain is visible before the first request.

The two that answer "did the fallback work": `gateway_failovers_total` counting up, and `gateway_provider_attempts_total` showing the failed attempt and the successful one in the same request.

## Grafana dashboard

The dashboard is in the repo as code, not as a screenshot:

```
deploy/
  docker-compose.yml                     Prometheus + Grafana, dashboard provisioned
  prometheus.yml                         scrape config for the gateway's /metrics
  grafana/provisioning/datasources/      Prometheus data source
  grafana/provisioning/dashboards/       dashboard provider: loads every JSON in the folder
  grafana/dashboards/llm-gateway.json    the dashboard, 19 panels over the metrics above
```

```bash
uvicorn gateway.main:create_app --factory --port 8080    # the gateway, on the host
cd deploy && GRAFANA_ADMIN_PASSWORD='pick-something' docker compose up -d
```

Grafana comes up at <http://localhost:3000> with the **LLM Gateway** dashboard
already in place: no import step, Prometheus wired as the default data source.
The panels cover fallback (failovers by reason and by route, attempts by outcome),
latency (p50/p95/p99 per provider, bucket counts, averages), traffic (requests by
status and serving provider, tokens), limits (rate-limited by kind) and startup
configuration (the provider chain and build info). Every query uses only the
metric names and labels in the table above.

[`deploy/README.md`](deploy/README.md) has the details, including what was
verified (`scripts/check_dashboard.py`, `promtool check config`, and every panel
query executed against a real Prometheus scraping real gateway instances) and what
was not (Grafana never ran here, so the dashboard has not been seen rendered, and
the compose stack was never started).

## Evidence that the fallback is real

`python3 scripts/demo_fallback.py` starts the actual gateway as a uvicorn process, points it at real HTTP servers, and makes each provider fail for real. Full output is in [`evidence/fallback-demo.txt`](evidence/fallback-demo.txt). Summary from the run captured here:

```
PASS  primary returns HTTP 503
PASS  primary refuses the connection
PASS  real Groq answers
PASS  real Groq rejects the key
4/4 scenarios passed
```

Scenario 1, first provider answering 503:

```
status   : 200
served by: ollama
attempts : 2
failovers: 1
chain    : groq(http_503) > ollama(ok)
gateway log lines:
  {"event": "provider_attempt", "provider": "groq", "outcome": "http_503", "status": 503, ...}
  {"event": "provider_failover", "from_provider": "groq", "to_provider": "ollama", "reason": "http_503", ...}
  {"event": "provider_attempt", "provider": "ollama", "outcome": "ok", "status": 200, ...}
metrics:
  gateway_failovers_total{from_provider="groq",reason="http_503",to_provider="ollama"} 1.0
  gateway_provider_attempts_total{outcome="http_503",provider="groq"} 1.0
  gateway_provider_attempts_total{outcome="ok",provider="ollama"} 1.0
```

Scenario 3 was a real call to Groq (`openai/gpt-oss-20b`), served in 378 ms with 193 tokens. Scenario 4 gave Groq a deliberately invalid key: `api.groq.com` answered `401 Invalid API Key`, and the call was served by the next provider.

Two honest notes on the demo. Scenarios 1, 2 and 4 use a local stub as the backup provider: it speaks the same OpenAI-compatible API that Ollama exposes at `/v1/chat/completions`, but Ollama itself was not installed where this was built, so the stub stands in for it. And the "real Groq" scenarios need `GROQ_API_KEY` in the environment; without it they are skipped rather than faked.

## Tests

```bash
python3 -m pytest -q
# 32 passed
```

Covered: healthy primary, 5xx failover, connection-refused failover, timeout failover, 429 failover, 400 not retried, all-providers-failed 502 with the attempt trail, per-provider model override, bearer key forwarding, auth (missing/wrong/right key, `x-api-key`), open dev mode, per-minute limit, daily request budget, daily token budget counted from provider usage, streaming refusal, health and metrics endpoints (including a scrape before any request), and the token bucket on its own (burst, refill, capacity, per-team isolation, daily reset, Redis misconfiguration). The provider stubs are real HTTP servers on real sockets, so the failover tests exercise the same code path as production.

## Layout

```
gateway/
  config.py      providers, teams, rate-limit backend; keys from the environment
  upstream.py    the provider chain: attempt, classify the failure, move on
  ratelimit.py   token bucket + daily budgets, memory and Redis backends
  metrics.py     Prometheus registry
  main.py        FastAPI app: auth, limits, proxy, /healthz, /metrics
tests/           32 tests against real stub servers
scripts/         demo_fallback.py - makes failover happen and prints the evidence;
                 check_dashboard.py and verify_dashboard_queries.py - dashboard checks
deploy/          prometheus.yml, docker-compose.yml, Grafana provisioning + dashboard JSON
evidence/        captured demo output, test run and dashboard query check
```

## What I would build next

1. Streaming with failover only before the first token is sent, and a clear error after it.
2. Per-provider cost accounting, so a team budget is in money and not just tokens.
3. A circuit breaker: after N consecutive failures, skip a provider for 30 seconds instead of paying its timeout on every call.
4. Alert rules next to the dashboard (failover rate, all providers down, rate-limit share), so the dashboard has something watching it.
