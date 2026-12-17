"""Walking the provider chain.

The rule this file exists for: a call is served by the first provider that can
answer it, and every step of that walk is recorded in the attempt list, the
logs and the metrics. A fallback that is not visible in the metrics is a claim,
not a feature.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Callable

import httpx

from .config import ProviderConfig
from .metrics import GatewayMetrics

# Statuses that mean "this provider cannot serve the call, try the next one".
# Client errors about *the request itself* (400, 404, 422) are deliberately not
# here: another provider would reject them the same way, and failing over would
# only hide the real error from the caller.
FAILOVER_STATUSES = frozenset({401, 402, 403, 408, 409, 425, 429, 500, 502, 503, 504})


@dataclass
class Attempt:
    provider: str
    outcome: str  # ok | timeout | connect_timeout | connect_error | http_<code>
    status_code: int | None
    latency_ms: float
    detail: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "outcome": self.outcome,
            "status_code": self.status_code,
            "latency_ms": round(self.latency_ms, 1),
            "detail": self.detail,
        }


@dataclass
class ChainResult:
    ok: bool
    attempts: list[Attempt] = field(default_factory=list)
    body: dict[str, Any] | None = None
    provider: str | None = None
    final_status: int = 502
    error_body: dict[str, Any] | None = None

    @property
    def failover_count(self) -> int:
        return max(0, len(self.attempts) - 1)

    def chain_summary(self) -> str:
        return " > ".join(f"{a.provider}({a.outcome})" for a in self.attempts)

    @property
    def last_reason(self) -> str:
        return self.attempts[-1].outcome if self.attempts else ""


def _upstream_error_detail(response: httpx.Response) -> str:
    try:
        payload = response.json()
    except ValueError:
        return response.text[:300]
    error = payload.get("error") if isinstance(payload, dict) else None
    if isinstance(error, dict):
        return str(error.get("message") or error)[:300]
    if error:
        return str(error)[:300]
    return str(payload)[:300]


async def run_chain(
    *,
    client: httpx.AsyncClient,
    providers: tuple[ProviderConfig, ...],
    payload: dict[str, Any],
    request_id: str,
    metrics: GatewayMetrics,
    team: str,
    log: Callable[..., None],
) -> ChainResult:
    attempts: list[Attempt] = []

    for index, provider in enumerate(providers):
        provider_payload = dict(payload)
        if provider.model:
            provider_payload["model"] = provider.model

        headers = {"content-type": "application/json"}
        headers.update(provider.extra_headers)
        api_key = provider.api_key()
        if api_key:
            headers["authorization"] = f"Bearer {api_key}"

        timeout = httpx.Timeout(
            provider.timeout_seconds, connect=min(5.0, provider.timeout_seconds)
        )
        started = time.perf_counter()
        response: httpx.Response | None = None
        attempt: Attempt | None = None

        try:
            response = await client.post(
                provider.endpoint(), json=provider_payload, headers=headers, timeout=timeout
            )
        except httpx.ConnectTimeout:
            attempt = Attempt(provider.name, "connect_timeout", None, (time.perf_counter() - started) * 1000)
        except httpx.TimeoutException:
            attempt = Attempt(provider.name, "timeout", None, (time.perf_counter() - started) * 1000)
        except httpx.TransportError as exc:
            attempt = Attempt(
                provider.name, "connect_error", None,
                (time.perf_counter() - started) * 1000, detail=f"{exc.__class__.__name__}: {exc}"[:300],
            )

        if attempt is None and response is not None:
            latency_ms = (time.perf_counter() - started) * 1000
            status = response.status_code
            metrics.latency.labels(provider=provider.name).observe(latency_ms / 1000)

            if 200 <= status < 300:
                try:
                    body = response.json()
                except ValueError:
                    body = {"error": {"type": "bad_upstream_response", "message": response.text[:300]}}
                    status = 502
                else:
                    attempts.append(Attempt(provider.name, "ok", status, latency_ms))
                    metrics.attempts.labels(provider=provider.name, outcome="ok").inc()
                    metrics.requests.labels(team=team, provider=provider.name, status="ok").inc()
                    log(
                        "provider_attempt", request_id=request_id, provider=provider.name,
                        outcome="ok", status=status, latency_ms=round(latency_ms, 1),
                        attempt=index + 1,
                    )
                    return ChainResult(
                        ok=True, attempts=attempts, body=body, provider=provider.name, final_status=status
                    )
                # non-JSON 2xx body: treat as a broken provider and fail over
                attempt = Attempt(provider.name, "bad_response", status, latency_ms)
            elif status in FAILOVER_STATUSES:
                attempt = Attempt(
                    provider.name, f"http_{status}", status, latency_ms,
                    detail=_upstream_error_detail(response),
                )
            else:
                # Not retryable: the provider understood the request and rejected
                # it. Return that answer rather than trying someone else.
                attempt = Attempt(
                    provider.name, f"http_{status}", status, latency_ms,
                    detail=_upstream_error_detail(response),
                )
                attempts.append(attempt)
                metrics.attempts.labels(provider=provider.name, outcome=attempt.outcome).inc()
                metrics.requests.labels(team=team, provider=provider.name, status="client_error").inc()
                log(
                    "provider_attempt", request_id=request_id, provider=provider.name,
                    outcome=attempt.outcome, status=status, latency_ms=round(latency_ms, 1),
                    attempt=index + 1, failover=False,
                )
                return ChainResult(
                    ok=False, attempts=attempts, provider=provider.name, final_status=status,
                    error_body=_client_error_body(response, provider.name, attempts),
                )

        assert attempt is not None
        attempts.append(attempt)
        metrics.attempts.labels(provider=provider.name, outcome=attempt.outcome).inc()
        log(
            "provider_attempt", request_id=request_id, provider=provider.name,
            outcome=attempt.outcome, status=attempt.status_code,
            latency_ms=round(attempt.latency_ms, 1), attempt=index + 1,
            detail=attempt.detail,
        )

        if index + 1 < len(providers):
            next_provider = providers[index + 1]
            metrics.failovers.labels(
                from_provider=provider.name, to_provider=next_provider.name, reason=attempt.outcome
            ).inc()
            log(
                "provider_failover", request_id=request_id, from_provider=provider.name,
                to_provider=next_provider.name, reason=attempt.outcome,
                detail=attempt.detail,
            )

    metrics.requests.labels(team=team, provider="none", status="upstream_unavailable").inc()
    log(
        "request_failed", request_id=request_id, reason="all_providers_failed",
        attempts=[a.as_dict() for a in attempts],
    )
    return ChainResult(
        ok=False,
        attempts=attempts,
        provider=None,
        final_status=502,
        error_body={
            "error": {
                "type": "upstream_unavailable",
                "message": "every configured provider failed for this request",
                "attempts": [a.as_dict() for a in attempts],
            }
        },
    )


def _client_error_body(
    response: httpx.Response, provider: str, attempts: list[Attempt]
) -> dict[str, Any]:
    try:
        payload = response.json()
    except ValueError:
        payload = None
    if isinstance(payload, dict) and "error" in payload:
        body = dict(payload)
    else:
        body = {
            "error": {
                "type": "upstream_client_error",
                "message": response.text[:300] or "provider rejected the request",
            }
        }
    body["gateway"] = {
        "provider": provider,
        "not_retried": True,
        "attempts": [a.as_dict() for a in attempts],
    }
    return body
