"""Per-team rate limiting and daily budgets.

Two backends behind one interface:

* ``memory`` (default) - a token bucket per team in this process. Needs no
  Redis, so the gateway runs on a laptop with nothing installed.
* ``redis`` - the same token bucket held in Redis, so several gateway
  replicas share one limit. Requires ``redis_url`` and the ``redis`` package.

A request costs one token. The bucket holds ``requests_per_minute`` tokens and
refills at ``requests_per_minute / 60`` tokens per second, so the limit is a
sustained rate with a one-minute burst.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable

from .config import ConfigError, RateLimitConfig, TeamConfig


@dataclass(frozen=True)
class Decision:
    allowed: bool
    kind: str = "ok"  # ok | request_rate | daily_requests | daily_tokens
    limit: int = 0
    remaining: float = 0.0
    retry_after_seconds: float = 0.0
    backend: str = "memory"


def _seconds_to_midnight(now: datetime) -> float:
    tomorrow = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return max(1.0, (tomorrow - now).total_seconds())


class RateLimiter:
    backend = "memory"

    def check_request(self, team: TeamConfig, cost: int = 1) -> Decision:  # pragma: no cover
        raise NotImplementedError

    def record_tokens(self, team: TeamConfig, tokens: int) -> None:
        """Record upstream token usage for the team's daily budget."""

    def usage(self, team: TeamConfig) -> dict[str, float]:
        return {}

    def close(self) -> None:
        pass


class InMemoryLimiter(RateLimiter):
    backend = "memory"

    def __init__(
        self,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._lock = threading.Lock()
        self._clock = clock
        self._wall_clock = wall_clock or (lambda: datetime.now(timezone.utc))
        self._buckets: dict[str, tuple[float, float]] = {}
        self._requests: dict[tuple[str, str], int] = {}
        self._tokens: dict[tuple[str, str], int] = {}

    def _day(self) -> str:
        return self._wall_clock().strftime("%Y-%m-%d")

    def check_request(self, team: TeamConfig, cost: int = 1) -> Decision:
        day = self._day()
        with self._lock:
            if team.daily_request_budget is not None:
                used = self._requests.get((team.name, day), 0)
                if used >= team.daily_request_budget:
                    return Decision(
                        False, "daily_requests", team.daily_request_budget, 0,
                        _seconds_to_midnight(self._wall_clock()), self.backend,
                    )
            if team.daily_token_budget is not None:
                used_tokens = self._tokens.get((team.name, day), 0)
                if used_tokens >= team.daily_token_budget:
                    return Decision(
                        False, "daily_tokens", team.daily_token_budget, 0,
                        _seconds_to_midnight(self._wall_clock()), self.backend,
                    )

            rpm = team.requests_per_minute
            remaining = 0.0
            if rpm and rpm > 0:
                capacity = float(rpm)
                refill = rpm / 60.0
                now = self._clock()
                tokens, last_seen = self._buckets.get(team.name, (capacity, now))
                tokens = min(capacity, tokens + max(0.0, now - last_seen) * refill)
                if tokens < cost:
                    self._buckets[team.name] = (tokens, now)
                    wait = (cost - tokens) / refill if refill else 60.0
                    return Decision(False, "request_rate", rpm, round(tokens, 3), round(wait, 3), self.backend)
                tokens -= cost
                self._buckets[team.name] = (tokens, now)
                remaining = tokens

            if team.daily_request_budget is not None:
                self._requests[(team.name, day)] = self._requests.get((team.name, day), 0) + 1
            return Decision(True, "ok", rpm or 0, round(remaining, 3), 0.0, self.backend)

    def record_tokens(self, team: TeamConfig, tokens: int) -> None:
        if tokens <= 0 or team.daily_token_budget is None:
            return
        day = self._day()
        with self._lock:
            self._tokens[(team.name, day)] = self._tokens.get((team.name, day), 0) + tokens

    def usage(self, team: TeamConfig) -> dict[str, float]:
        day = self._day()
        with self._lock:
            return {
                "requests_today": self._requests.get((team.name, day), 0),
                "tokens_today": self._tokens.get((team.name, day), 0),
            }


TOKEN_BUCKET_LUA = """
local key = KEYS[1]
local capacity = tonumber(ARGV[1])
local refill = tonumber(ARGV[2])
local now = tonumber(ARGV[3])
local cost = tonumber(ARGV[4])
local ttl = tonumber(ARGV[5])
local data = redis.call('HMGET', key, 'tokens', 'ts')
local tokens = tonumber(data[1])
local ts = tonumber(data[2])
if tokens == nil or ts == nil then
  tokens = capacity
  ts = now
end
local elapsed = now - ts
if elapsed < 0 then elapsed = 0 end
tokens = math.min(capacity, tokens + elapsed * refill)
local allowed = 0
local wait = 0
if tokens >= cost then
  tokens = tokens - cost
  allowed = 1
else
  if refill > 0 then wait = (cost - tokens) / refill else wait = 60 end
end
redis.call('HSET', key, 'tokens', tokens, 'ts', now)
redis.call('EXPIRE', key, ttl)
return {allowed, tostring(tokens), tostring(wait)}
"""


class RedisLimiter(RateLimiter):
    backend = "redis"

    def __init__(self, config: RateLimitConfig) -> None:
        try:
            import redis  # imported lazily: optional dependency
        except ImportError as exc:  # pragma: no cover - depends on install
            raise ConfigError(
                'rate_limit.backend is "redis" but the redis package is not installed. '
                "Run: pip install redis  (or set rate_limit.backend to \"memory\")."
            ) from exc
        if not config.redis_url:
            raise ConfigError('rate_limit.backend is "redis" but redis_url is empty')
        self._redis = redis
        self._client = redis.Redis.from_url(config.redis_url, decode_responses=True)
        self._namespace = config.namespace
        try:
            self._client.ping()
        except Exception as exc:  # pragma: no cover - needs a live server
            raise ConfigError(
                f'cannot reach Redis at the configured redis_url ({exc.__class__.__name__}). '
                'Start Redis or set rate_limit.backend to "memory".'
            ) from exc
        self._script = self._client.register_script(TOKEN_BUCKET_LUA)

    def _bucket_key(self, team: TeamConfig) -> str:
        return f"{self._namespace}:bucket:{team.name}"

    def _day_key(self, team: TeamConfig, what: str) -> str:
        day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        return f"{self._namespace}:day:{day}:{team.name}:{what}"

    def check_request(self, team: TeamConfig, cost: int = 1) -> Decision:
        now = datetime.now(timezone.utc)
        midnight = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        ttl = int((midnight - now).total_seconds()) + 60

        if team.daily_request_budget is not None:
            used = int(self._client.get(self._day_key(team, "requests")) or 0)
            if used >= team.daily_request_budget:
                return Decision(False, "daily_requests", team.daily_request_budget, 0,
                                _seconds_to_midnight(now), self.backend)
        if team.daily_token_budget is not None:
            used_tokens = int(self._client.get(self._day_key(team, "tokens")) or 0)
            if used_tokens >= team.daily_token_budget:
                return Decision(False, "daily_tokens", team.daily_token_budget, 0,
                                _seconds_to_midnight(now), self.backend)

        rpm = team.requests_per_minute
        remaining = 0.0
        if rpm and rpm > 0:
            allowed, tokens, wait = self._script(
                keys=[self._bucket_key(team)],
                args=[rpm, rpm / 60.0, time.time(), cost, ttl],
            )
            if int(allowed) != 1:
                return Decision(False, "request_rate", rpm, round(float(tokens), 3),
                                round(float(wait), 3), self.backend)
            remaining = float(tokens)

        if team.daily_request_budget is not None:
            key = self._day_key(team, "requests")
            pipe = self._client.pipeline()
            pipe.incr(key)
            pipe.expire(key, ttl)
            pipe.execute()
        return Decision(True, "ok", rpm or 0, round(remaining, 3), 0.0, self.backend)

    def record_tokens(self, team: TeamConfig, tokens: int) -> None:
        if tokens <= 0 or team.daily_token_budget is None:
            return
        key = self._day_key(team, "tokens")
        pipe = self._client.pipeline()
        pipe.incrby(key, tokens)
        pipe.expire(key, 86400)
        pipe.execute()

    def usage(self, team: TeamConfig) -> dict[str, float]:
        return {
            "requests_today": int(self._client.get(self._day_key(team, "requests")) or 0),
            "tokens_today": int(self._client.get(self._day_key(team, "tokens")) or 0),
        }

    def close(self) -> None:
        try:
            self._client.close()
        except Exception:  # pragma: no cover
            pass


def build_limiter(config: RateLimitConfig) -> RateLimiter:
    if config.backend == "redis":
        return RedisLimiter(config)
    if config.backend == "memory":
        return InMemoryLimiter()
    raise ConfigError(f'unknown rate_limit.backend: {config.backend!r}')
