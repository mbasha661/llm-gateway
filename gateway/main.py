"""The gateway app: one OpenAI-compatible endpoint in front of N providers."""

from __future__ import annotations

import json
import logging
import math
import os
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, Response

from . import __version__
from .config import GatewayConfig, TeamConfig, load_config
from .metrics import GatewayMetrics
from .ratelimit import build_limiter
from .upstream import run_chain

logger = logging.getLogger("gateway")


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "event": record.getMessage(),
        }
        fields = getattr(record, "fields", None)
        if fields:
            payload.update(fields)
        return json.dumps(payload, default=str)


def configure_logging(level: int | None = None) -> None:
    if level is None:
        level = getattr(logging, os.environ.get("GATEWAY_LOG_LEVEL", "INFO").upper(), logging.INFO)
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter())
    gateway_logger = logging.getLogger("gateway")
    gateway_logger.handlers[:] = [handler]
    gateway_logger.setLevel(level)
    gateway_logger.propagate = False


def log_event(event: str, **fields: Any) -> None:
    logger.info(event, extra={"fields": fields})


def _caller_key(request: Request) -> str:
    header = request.headers.get("authorization", "")
    if header.lower().startswith("bearer "):
        return header[7:].strip()
    return request.headers.get("x-api-key", "").strip()


def _authenticate(config: GatewayConfig, request: Request) -> TeamConfig:
    team = config.team_for_key(_caller_key(request))
    if team is None:
        raise HTTPException(
            status_code=401,
            detail={"type": "authentication_error", "message": "missing or invalid API key"},
        )
    return team


def create_app(config: GatewayConfig | None = None) -> FastAPI:
    cfg = config if config is not None else load_config()
    configure_logging()
    metrics = GatewayMetrics()
    limiter = build_limiter(cfg.rate_limit)
    metrics.info.labels(version=__version__).set(1)
    for position, provider in enumerate(cfg.providers):
        metrics.upstreams.labels(provider=provider.name, position=str(position)).set(1)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.client = httpx.AsyncClient()
        log_event(
            "gateway_started",
            version=__version__,
            providers=[p.name for p in cfg.providers],
            teams=[t.name for t in cfg.teams] or ["anonymous"],
            rate_limit_backend=limiter.backend,
        )
        try:
            yield
        finally:
            await app.state.client.aclose()
            limiter.close()
            log_event("gateway_stopped")

    app = FastAPI(
        title="LLM Gateway",
        version=__version__,
        summary="One proxy every LLM call runs through, with provider fallback.",
        lifespan=lifespan,
    )
    app.state.config = cfg
    app.state.metrics = metrics
    app.state.limiter = limiter

    @app.get("/healthz")
    async def healthz() -> dict[str, Any]:
        return {
            "status": "ok",
            "version": __version__,
            "providers": [
                {
                    "name": p.name,
                    "base_url": p.base_url,
                    "model": p.model,
                    "timeout_seconds": p.timeout_seconds,
                    "key_configured": bool(p.api_key()) if p.api_key_env else True,
                }
                for p in cfg.providers
            ],
            "rate_limit_backend": limiter.backend,
            "teams": [t.name for t in cfg.teams] or ["anonymous"],
        }

    @app.get("/metrics")
    async def metrics_endpoint() -> Response:
        return Response(content=metrics.render(), media_type=metrics.content_type())

    @app.get("/v1/models")
    async def models(request: Request) -> dict[str, Any]:
        _authenticate(cfg, request)
        return {
            "object": "list",
            "data": [
                {"id": p.model or p.name, "object": "model", "owned_by": p.name}
                for p in cfg.providers
            ],
        }

    @app.post("/v1/chat/completions")
    async def chat_completions(request: Request):
        request_id = uuid.uuid4().hex
        started = time.perf_counter()
        team = _authenticate(cfg, request)

        try:
            payload = await request.json()
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise HTTPException(
                status_code=400,
                detail={"type": "invalid_request_error", "message": "body must be JSON"},
            )
        if not isinstance(payload, dict) or not payload.get("messages"):
            raise HTTPException(
                status_code=400,
                detail={
                    "type": "invalid_request_error",
                    "message": "body must be an OpenAI chat-completions object with messages",
                },
            )
        if payload.get("stream"):
            raise HTTPException(
                status_code=400,
                detail={
                    "type": "unsupported_parameter",
                    "message": "stream=true is not implemented by this gateway; send a non-streaming request",
                },
            )

        decision = limiter.check_request(team)
        if not decision.allowed:
            metrics.rate_limited.labels(team=team.name, kind=decision.kind).inc()
            retry_after = max(1, math.ceil(decision.retry_after_seconds))
            log_event(
                "rate_limited", request_id=request_id, team=team.name, kind=decision.kind,
                limit=decision.limit, retry_after_seconds=decision.retry_after_seconds,
            )
            return JSONResponse(
                status_code=429,
                content={
                    "error": {
                        "type": "rate_limit_error",
                        "code": decision.kind,
                        "message": (
                            f"limit of {decision.limit} reached for team {team.name}; "
                            f"retry in {retry_after}s"
                        ),
                    }
                },
                headers={
                    "x-request-id": request_id,
                    "retry-after": str(retry_after),
                    "x-ratelimit-limit": str(decision.limit),
                    "x-ratelimit-remaining": str(int(decision.remaining)),
                    "x-ratelimit-backend": decision.backend,
                },
            )

        log_event(
            "request_start", request_id=request_id, team=team.name,
            model=payload.get("model"), messages=len(payload.get("messages") or []),
            providers=[p.name for p in cfg.providers],
        )

        result = await run_chain(
            client=request.app.state.client,
            providers=cfg.providers,
            payload=payload,
            request_id=request_id,
            metrics=metrics,
            team=team.name,
            log=log_event,
        )

        usage = (result.body or {}).get("usage") or {}
        total_tokens = usage.get("total_tokens")
        if isinstance(total_tokens, int) and total_tokens > 0 and result.provider:
            metrics.tokens.labels(team=team.name, provider=result.provider).inc(total_tokens)
            limiter.record_tokens(team, total_tokens)

        headers = {
            "x-request-id": request_id,
            "x-gateway-attempts": str(len(result.attempts)),
            "x-gateway-failovers": str(result.failover_count),
            "x-gateway-chain": result.chain_summary(),
            "x-gateway-latency-ms": str(round((time.perf_counter() - started) * 1000, 1)),
        }
        if result.provider:
            headers["x-gateway-provider"] = result.provider

        if result.ok:
            log_event(
                "request_complete", request_id=request_id, team=team.name,
                provider=result.provider, failovers=result.failover_count,
                tokens=total_tokens, latency_ms=round((time.perf_counter() - started) * 1000, 1),
            )
            return JSONResponse(status_code=result.final_status, content=result.body, headers=headers)

        return JSONResponse(
            status_code=result.final_status, content=result.error_body or {"error": {"type": "gateway_error"}},
            headers=headers,
        )

    return app

# Run it with:  uvicorn gateway.main:create_app --factory
# The factory form means the config file is read when the server starts, not
# when the module is imported.
