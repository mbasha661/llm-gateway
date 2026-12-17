"""The token bucket itself, with a clock we control."""

from __future__ import annotations

from datetime import datetime, timezone

from gateway.config import RateLimitConfig, TeamConfig
from gateway.ratelimit import InMemoryLimiter, build_limiter


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def test_bucket_allows_the_burst_then_denies():
    clock = FakeClock()
    limiter = InMemoryLimiter(clock=clock)
    team = TeamConfig(name="t", api_key="k", requests_per_minute=3)

    assert [limiter.check_request(team).allowed for _ in range(3)] == [True, True, True]
    denied = limiter.check_request(team)
    assert denied.allowed is False
    assert denied.kind == "request_rate"
    assert denied.retry_after_seconds > 0


def test_bucket_refills_over_time():
    clock = FakeClock()
    limiter = InMemoryLimiter(clock=clock)
    team = TeamConfig(name="t", api_key="k", requests_per_minute=60)

    for _ in range(60):
        assert limiter.check_request(team).allowed is True
    assert limiter.check_request(team).allowed is False

    clock.advance(1.0)  # one token per second at 60 rpm
    assert limiter.check_request(team).allowed is True
    assert limiter.check_request(team).allowed is False


def test_refill_never_exceeds_capacity():
    clock = FakeClock()
    limiter = InMemoryLimiter(clock=clock)
    team = TeamConfig(name="t", api_key="k", requests_per_minute=2)

    limiter.check_request(team)
    clock.advance(3600)
    assert limiter.check_request(team).allowed is True
    assert limiter.check_request(team).allowed is True
    assert limiter.check_request(team).allowed is False


def test_zero_rpm_means_no_rate_limit():
    limiter = InMemoryLimiter(clock=FakeClock())
    team = TeamConfig(name="t", api_key="k", requests_per_minute=0)
    assert all(limiter.check_request(team).allowed for _ in range(500))


def test_teams_are_limited_independently():
    limiter = InMemoryLimiter(clock=FakeClock())
    one = TeamConfig(name="one", api_key="a", requests_per_minute=1)
    two = TeamConfig(name="two", api_key="b", requests_per_minute=1)

    assert limiter.check_request(one).allowed is True
    assert limiter.check_request(one).allowed is False
    assert limiter.check_request(two).allowed is True


def test_daily_token_budget_stops_after_the_allowance():
    limiter = InMemoryLimiter(clock=FakeClock())
    team = TeamConfig(name="t", api_key="k", requests_per_minute=0, daily_token_budget=100)

    assert limiter.check_request(team).allowed is True
    limiter.record_tokens(team, 60)
    assert limiter.check_request(team).allowed is True
    limiter.record_tokens(team, 60)
    denied = limiter.check_request(team)
    assert denied.allowed is False
    assert denied.kind == "daily_tokens"
    assert limiter.usage(team)["tokens_today"] == 120


def test_daily_counters_reset_on_a_new_day():
    wall = {"now": datetime(2026, 12, 17, 23, 59, tzinfo=timezone.utc)}
    limiter = InMemoryLimiter(clock=FakeClock(), wall_clock=lambda: wall["now"])
    team = TeamConfig(name="t", api_key="k", requests_per_minute=0, daily_request_budget=1)

    assert limiter.check_request(team).allowed is True
    assert limiter.check_request(team).allowed is False

    wall["now"] = datetime(2026, 12, 18, 0, 1, tzinfo=timezone.utc)
    assert limiter.check_request(team).allowed is True


def test_build_limiter_defaults_to_memory():
    assert build_limiter(RateLimitConfig(backend="memory")).backend == "memory"


def test_redis_backend_without_url_is_a_clear_error():
    import pytest

    from gateway.config import ConfigError

    with pytest.raises(ConfigError):
        build_limiter(RateLimitConfig(backend="redis", redis_url=None))
