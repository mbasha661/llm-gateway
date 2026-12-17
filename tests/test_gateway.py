"""Auth, rate limits, budgets and the operational endpoints."""

from __future__ import annotations

from fastapi.testclient import TestClient

from gateway.config import GatewayConfig, ProviderConfig, RateLimitConfig, TeamConfig
from gateway.main import create_app

CHAT = {"model": "llama-3.1-8b-instant", "messages": [{"role": "user", "content": "hi"}]}
TEAM = TeamConfig(name="demo", api_key="demo-key", requests_per_minute=60)


def build(base_url: str, teams: tuple[TeamConfig, ...] = (TEAM,)) -> TestClient:
    config = GatewayConfig(
        providers=(ProviderConfig(name="primary", base_url=base_url, model="stub-model"),),
        teams=teams,
        rate_limit=RateLimitConfig(backend="memory"),
    )
    return TestClient(create_app(config))


def auth(key: str = "demo-key") -> dict[str, str]:
    return {"authorization": f"Bearer {key}"}


def test_missing_key_is_rejected(stub):
    primary = stub("ok")
    with build(primary.base_url) as client:
        response = client.post("/v1/chat/completions", json=CHAT)
    assert response.status_code == 401
    assert primary.requests == []


def test_wrong_key_is_rejected(stub):
    primary = stub("ok")
    with build(primary.base_url) as client:
        response = client.post("/v1/chat/completions", json=CHAT, headers=auth("nope"))
    assert response.status_code == 401


def test_right_key_passes(stub):
    primary = stub("ok")
    with build(primary.base_url) as client:
        response = client.post("/v1/chat/completions", json=CHAT, headers=auth())
    assert response.status_code == 200


def test_x_api_key_header_also_works(stub):
    primary = stub("ok")
    with build(primary.base_url) as client:
        response = client.post("/v1/chat/completions", json=CHAT, headers={"x-api-key": "demo-key"})
    assert response.status_code == 200


def test_no_teams_configured_means_open_dev_mode(stub):
    primary = stub("ok")
    with build(primary.base_url, teams=()) as client:
        response = client.post("/v1/chat/completions", json=CHAT)
    assert response.status_code == 200


def test_rate_limit_rejects_the_third_call(stub):
    primary = stub("ok")
    team = TeamConfig(name="tiny", api_key="k", requests_per_minute=2)
    with build(primary.base_url, teams=(team,)) as client:
        first = client.post("/v1/chat/completions", json=CHAT, headers=auth("k"))
        second = client.post("/v1/chat/completions", json=CHAT, headers=auth("k"))
        third = client.post("/v1/chat/completions", json=CHAT, headers=auth("k"))
        text = client.get("/metrics").text

    assert first.status_code == 200 and second.status_code == 200
    assert third.status_code == 429
    assert third.json()["error"]["code"] == "request_rate"
    assert int(third.headers["retry-after"]) >= 1
    assert 'gateway_rate_limited_total{kind="request_rate",team="tiny"} 1.0' in text
    assert len(primary.requests) == 2


def test_daily_request_budget(stub):
    primary = stub("ok")
    team = TeamConfig(name="daily", api_key="k", requests_per_minute=0, daily_request_budget=1)
    with build(primary.base_url, teams=(team,)) as client:
        first = client.post("/v1/chat/completions", json=CHAT, headers=auth("k"))
        second = client.post("/v1/chat/completions", json=CHAT, headers=auth("k"))

    assert first.status_code == 200
    assert second.status_code == 429
    assert second.json()["error"]["code"] == "daily_requests"


def test_daily_token_budget_counts_usage_from_the_provider(stub):
    primary = stub("ok", usage={"prompt_tokens": 8, "completion_tokens": 4, "total_tokens": 12})
    team = TeamConfig(name="tokens", api_key="k", requests_per_minute=0, daily_token_budget=10)
    with build(primary.base_url, teams=(team,)) as client:
        first = client.post("/v1/chat/completions", json=CHAT, headers=auth("k"))
        second = client.post("/v1/chat/completions", json=CHAT, headers=auth("k"))

    assert first.status_code == 200
    assert second.status_code == 429
    assert second.json()["error"]["code"] == "daily_tokens"


def test_streaming_is_refused_with_a_clear_message(stub):
    primary = stub("ok")
    with build(primary.base_url) as client:
        response = client.post(
            "/v1/chat/completions", json={**CHAT, "stream": True}, headers=auth()
        )
    assert response.status_code == 400
    assert response.json()["detail"]["type"] == "unsupported_parameter"
    assert primary.requests == []


def test_body_without_messages_is_rejected(stub):
    primary = stub("ok")
    with build(primary.base_url) as client:
        response = client.post("/v1/chat/completions", json={"model": "x"}, headers=auth())
    assert response.status_code == 400


def test_healthz_reports_the_chain(stub):
    primary = stub("ok")
    with build(primary.base_url) as client:
        body = client.get("/healthz").json()
    assert body["status"] == "ok"
    assert body["providers"][0]["name"] == "primary"
    assert body["rate_limit_backend"] == "memory"


def test_metrics_endpoint_is_prometheus_text(stub):
    primary = stub("ok")
    with build(primary.base_url) as client:
        client.post("/v1/chat/completions", json=CHAT, headers=auth())
        response = client.get("/metrics")
    assert response.status_code == 200
    assert "text/plain" in response.headers["content-type"]
    assert "gateway_requests_total" in response.text


def test_models_endpoint_lists_providers(stub):
    primary = stub("ok")
    with build(primary.base_url) as client:
        body = client.get("/v1/models", headers=auth()).json()
    assert body["data"][0]["id"] == "stub-model"


def test_metrics_are_present_before_any_request(stub):
    primary = stub("ok")
    with build(primary.base_url) as client:
        text = client.get("/metrics").text
    assert 'gateway_upstreams_configured{position="0",provider="primary"} 1.0' in text
    assert "gateway_info{" in text
