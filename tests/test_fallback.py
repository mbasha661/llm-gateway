"""The point of the project: a failing provider is replaced, visibly."""

from __future__ import annotations

from fastapi.testclient import TestClient

from gateway.config import GatewayConfig, ProviderConfig, RateLimitConfig
from gateway.main import create_app

CHAT = {"model": "llama-3.1-8b-instant", "messages": [{"role": "user", "content": "hi"}]}


def provider(name: str, base_url: str, model: str = "stub-model", timeout: float = 5.0) -> ProviderConfig:
    return ProviderConfig(name=name, base_url=base_url, model=model, timeout_seconds=timeout)


def make_client(*providers: ProviderConfig) -> TestClient:
    config = GatewayConfig(
        providers=tuple(providers),
        teams=(),
        rate_limit=RateLimitConfig(backend="memory"),
    )
    return TestClient(create_app(config))


def metrics_text(client: TestClient) -> str:
    return client.get("/metrics").text


def test_healthy_primary_serves_without_failover(stub):
    primary = stub("ok", content="served by primary")
    secondary = stub("ok", content="served by secondary")
    with make_client(provider("primary", primary.base_url), provider("secondary", secondary.base_url)) as client:
        response = client.post("/v1/chat/completions", json=CHAT)

    assert response.status_code == 200
    assert response.headers["x-gateway-provider"] == "primary"
    assert response.headers["x-gateway-attempts"] == "1"
    assert response.headers["x-gateway-failovers"] == "0"
    assert response.json()["choices"][0]["message"]["content"] == "served by primary"
    assert secondary.requests == []
    assert "gateway_failovers_total" not in metrics_text(client).split("gateway_requests_total")[0]


def test_5xx_primary_fails_over_to_secondary(stub):
    primary = stub("503")
    secondary = stub("ok", content="served by secondary")
    with make_client(provider("primary", primary.base_url), provider("secondary", secondary.base_url)) as client:
        response = client.post("/v1/chat/completions", json=CHAT)
        text = metrics_text(client)

    assert response.status_code == 200
    assert response.headers["x-gateway-provider"] == "secondary"
    assert response.headers["x-gateway-attempts"] == "2"
    assert response.headers["x-gateway-failovers"] == "1"
    assert response.headers["x-gateway-chain"] == "primary(http_503) > secondary(ok)"
    assert response.json()["choices"][0]["message"]["content"] == "served by secondary"
    assert len(primary.requests) == 1 and len(secondary.requests) == 1
    assert 'gateway_failovers_total{from_provider="primary",reason="http_503",to_provider="secondary"} 1.0' in text
    assert 'gateway_provider_attempts_total{outcome="http_503",provider="primary"} 1.0' in text
    assert 'gateway_provider_attempts_total{outcome="ok",provider="secondary"} 1.0' in text


def test_connection_refused_fails_over(stub, dead_url):
    secondary = stub("ok", content="served after a refused connection")
    with make_client(provider("primary", dead_url), provider("secondary", secondary.base_url)) as client:
        response = client.post("/v1/chat/completions", json=CHAT)

    assert response.status_code == 200
    assert response.headers["x-gateway-provider"] == "secondary"
    assert response.headers["x-gateway-chain"].startswith("primary(connect_error)")
    assert response.json()["choices"][0]["message"]["content"] == "served after a refused connection"


def test_timeout_fails_over(stub):
    slow = stub("ok", delay=0.8)
    secondary = stub("ok", content="served after a timeout")
    with make_client(
        provider("primary", slow.base_url, timeout=0.3),
        provider("secondary", secondary.base_url),
    ) as client:
        response = client.post("/v1/chat/completions", json=CHAT)

    assert response.status_code == 200
    assert response.headers["x-gateway-provider"] == "secondary"
    assert response.headers["x-gateway-chain"].startswith("primary(timeout)")


def test_429_fails_over(stub):
    primary = stub("429")
    secondary = stub("ok")
    with make_client(provider("primary", primary.base_url), provider("secondary", secondary.base_url)) as client:
        response = client.post("/v1/chat/completions", json=CHAT)

    assert response.status_code == 200
    assert response.headers["x-gateway-chain"] == "primary(http_429) > secondary(ok)"


def test_400_is_returned_not_retried(stub):
    primary = stub("400")
    secondary = stub("ok")
    with make_client(provider("primary", primary.base_url), provider("secondary", secondary.base_url)) as client:
        response = client.post("/v1/chat/completions", json=CHAT)

    assert response.status_code == 400
    assert response.headers["x-gateway-provider"] == "primary"
    assert response.json()["gateway"]["not_retried"] is True
    assert secondary.requests == [], "a bad request must not be replayed against another provider"


def test_all_providers_failing_returns_502_with_the_attempt_trail(stub):
    first = stub("500")
    second = stub("503")
    with make_client(provider("first", first.base_url), provider("second", second.base_url)) as client:
        response = client.post("/v1/chat/completions", json=CHAT)

    assert response.status_code == 502
    body = response.json()
    assert body["error"]["type"] == "upstream_unavailable"
    assert [a["provider"] for a in body["error"]["attempts"]] == ["first", "second"]
    assert response.headers["x-gateway-failovers"] == "1"
    assert "x-gateway-provider" not in response.headers


def test_provider_model_overrides_the_request_model(stub):
    primary = stub("ok")
    with make_client(provider("primary", primary.base_url, model="llama3.2")) as client:
        client.post("/v1/chat/completions", json=CHAT)

    assert primary.requests[0]["payload"]["model"] == "llama3.2"
    assert primary.requests[0]["path"] == "/v1/chat/completions"


def test_provider_api_key_is_sent_as_bearer(stub, monkeypatch):
    primary = stub("ok")
    monkeypatch.setenv("TEST_PROVIDER_KEY", "sk-test-123")
    configured = ProviderConfig(
        name="primary", base_url=primary.base_url, model="stub-model",
        api_key_env="TEST_PROVIDER_KEY", timeout_seconds=5.0,
    )
    with make_client(configured) as client:
        client.post("/v1/chat/completions", json=CHAT)

    assert primary.requests[0]["headers"]["authorization"] == "Bearer sk-test-123"
