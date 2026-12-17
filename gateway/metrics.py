"""Prometheus metrics, in a registry owned by one gateway instance."""

from __future__ import annotations

from prometheus_client import (
    CONTENT_TYPE_LATEST,
    CollectorRegistry,
    Counter,
    Gauge,
    Histogram,
    generate_latest,
)


class GatewayMetrics:
    """One private registry per app, so tests never share counter state."""

    def __init__(self) -> None:
        self.registry = CollectorRegistry()
        self.requests = Counter(
            "gateway_requests_total",
            "Client requests, by the provider that served them and the outcome.",
            ["team", "provider", "status"],
            registry=self.registry,
        )
        self.attempts = Counter(
            "gateway_provider_attempts_total",
            "Individual upstream attempts, by provider and outcome.",
            ["provider", "outcome"],
            registry=self.registry,
        )
        self.failovers = Counter(
            "gateway_failovers_total",
            "Times a call moved from one provider to the next, and why.",
            ["from_provider", "to_provider", "reason"],
            registry=self.registry,
        )
        self.latency = Histogram(
            "gateway_provider_latency_seconds",
            "Upstream call latency, per provider.",
            ["provider"],
            registry=self.registry,
            buckets=(0.05, 0.1, 0.25, 0.5, 1.0, 2.0, 5.0, 10.0, 30.0),
        )
        self.rate_limited = Counter(
            "gateway_rate_limited_total",
            "Requests rejected by the rate limiter, by team and limit kind.",
            ["team", "kind"],
            registry=self.registry,
        )
        self.tokens = Counter(
            "gateway_tokens_total",
            "Upstream tokens reported in responses, by team and provider.",
            ["team", "provider"],
            registry=self.registry,
        )
        # Set at startup so a fresh scrape is never empty and the chain is
        # visible before the first request.
        self.upstreams = Gauge(
            "gateway_upstreams_configured",
            "Providers in the failover chain (1 = configured).",
            ["provider", "position"],
            registry=self.registry,
        )
        self.info = Gauge(
            "gateway_info",
            "Gateway build information (always 1).",
            ["version"],
            registry=self.registry,
        )

    def render(self) -> bytes:
        return generate_latest(self.registry)

    @staticmethod
    def content_type() -> str:
        return CONTENT_TYPE_LATEST
