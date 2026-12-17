"""Configuration for the LLM gateway.

Everything that decides *where* a call can go lives here: the ordered provider
chain, the teams (API keys) that may call the gateway, and the rate-limit
backend. Providers are tried in the order they are listed.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


class ConfigError(RuntimeError):
    """Raised when the gateway configuration cannot be used."""


@dataclass(frozen=True)
class ProviderConfig:
    """One upstream, speaking the OpenAI chat-completions API."""

    name: str
    base_url: str
    model: str | None = None
    api_key_env: str | None = None
    timeout_seconds: float = 20.0
    extra_headers: dict[str, str] = field(default_factory=dict)

    def api_key(self) -> str | None:
        """The key is read from the environment, never stored in config."""
        if not self.api_key_env:
            return None
        return os.environ.get(self.api_key_env) or None

    def endpoint(self) -> str:
        return self.base_url.rstrip("/") + "/chat/completions"


@dataclass(frozen=True)
class TeamConfig:
    """A caller of the gateway: one API key, one rate limit, optional budgets."""

    name: str
    api_key: str = ""
    requests_per_minute: int = 60
    daily_request_budget: int | None = None
    daily_token_budget: int | None = None


@dataclass(frozen=True)
class RateLimitConfig:
    backend: str = "memory"  # "memory" (default, no Redis) or "redis"
    redis_url: str | None = None
    namespace: str = "llm-gateway"


@dataclass(frozen=True)
class GatewayConfig:
    providers: tuple[ProviderConfig, ...]
    teams: tuple[TeamConfig, ...] = ()
    rate_limit: RateLimitConfig = RateLimitConfig()

    @property
    def provider_names(self) -> list[str]:
        return [p.name for p in self.providers]

    def team_for_key(self, api_key: str | None) -> TeamConfig | None:
        """Resolve a caller to a team.

        With no teams configured the gateway runs in open dev mode and every
        caller is treated as one anonymous team with no limit.
        """
        if not self.teams:
            return TeamConfig(name="anonymous", api_key="", requests_per_minute=0)
        if not api_key:
            return None
        for team in self.teams:
            if api_key == team.api_key:
                return team
        return None


def _provider_from_dict(raw: dict[str, Any]) -> ProviderConfig:
    if not raw.get("name") or not raw.get("base_url"):
        raise ConfigError("each provider needs a name and a base_url")
    timeout = raw.get("timeout_seconds", 20.0)
    try:
        timeout = float(timeout)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"provider {raw['name']}: timeout_seconds must be a number") from exc
    if timeout <= 0:
        raise ConfigError(f"provider {raw['name']}: timeout_seconds must be positive")
    return ProviderConfig(
        name=str(raw["name"]),
        base_url=str(raw["base_url"]),
        model=raw.get("model"),
        api_key_env=raw.get("api_key_env"),
        timeout_seconds=timeout,
        extra_headers=dict(raw.get("extra_headers") or {}),
    )


def _team_from_dict(raw: dict[str, Any]) -> TeamConfig:
    if not raw.get("name"):
        raise ConfigError("each team needs a name")
    return TeamConfig(
        name=str(raw["name"]),
        api_key=str(raw.get("api_key", "")),
        requests_per_minute=int(raw.get("requests_per_minute", 60)),
        daily_request_budget=(
            int(raw["daily_request_budget"]) if raw.get("daily_request_budget") is not None else None
        ),
        daily_token_budget=(
            int(raw["daily_token_budget"]) if raw.get("daily_token_budget") is not None else None
        ),
    )


def config_from_dict(raw: dict[str, Any]) -> GatewayConfig:
    providers = tuple(_provider_from_dict(p) for p in raw.get("providers") or ())
    if not providers:
        raise ConfigError("config must declare at least one provider")
    names = [p.name for p in providers]
    if len(set(names)) != len(names):
        raise ConfigError("provider names must be unique")
    teams = tuple(_team_from_dict(t) for t in raw.get("teams") or ())
    limit_raw = raw.get("rate_limit") or {}
    backend = str(limit_raw.get("backend", "memory")).lower()
    if backend not in {"memory", "redis"}:
        raise ConfigError('rate_limit.backend must be "memory" or "redis"')
    redis_url = limit_raw.get("redis_url") or os.environ.get("REDIS_URL")
    if backend == "redis" and not redis_url:
        raise ConfigError('rate_limit.backend is "redis" but no redis_url (or REDIS_URL) was given')
    return GatewayConfig(
        providers=providers,
        teams=teams,
        rate_limit=RateLimitConfig(
            backend=backend,
            redis_url=redis_url,
            namespace=str(limit_raw.get("namespace", "llm-gateway")),
        ),
    )


def load_config(path: str | os.PathLike[str] | None = None) -> GatewayConfig:
    resolved = Path(path or os.environ.get("GATEWAY_CONFIG", "config.json"))
    if not resolved.exists():
        raise ConfigError(
            f"config file not found: {resolved}. Copy config.example.json to config.json "
            "or set GATEWAY_CONFIG to the file you want to use."
        )
    try:
        raw = json.loads(resolved.read_text())
    except json.JSONDecodeError as exc:
        raise ConfigError(f"{resolved} is not valid JSON: {exc}") from exc
    return config_from_dict(raw)
