"""SENTRA AI production API — FastAPI application.

This is the backend service behind the SENTRA AI website. The browser never talks
to it directly: the Next.js server-side proxy forwards ``/api/*`` here, so the
public product stays a single origin.

Design notes
------------
* Every endpoint delegates to the existing Sentra services (``MonitoringService``,
  ``AgentService``, ``AnalyticsService``, ``NotificationService``,
  ``DemoService``) through the service graph in :mod:`sentinel.api.serve`. No ML,
  RAG or AI logic is reimplemented here.
* Responses use the same envelope as the rest of the product:
  ``{"ok": true, "data": ...}`` so the frontend contract is unchanged.
* The canonical REST names required by the product spec are the primary routes.
  The earlier bridge names (``/api/series``, ``/api/investigate`` ...) are kept as
  aliases so existing pages keep working.
* Persistence is chosen by :mod:`sentinel.database`: Supabase when
  ``SUPABASE_URL`` + ``SUPABASE_KEY`` are set, otherwise local SQLite for
  development and demos. Callers never branch on it.

Run locally::

    python -m uvicorn sentinel.api.server:app --host 0.0.0.0 --port 8787
"""

from __future__ import annotations

import json
import logging
import math
import os
import traceback
import uuid
from contextlib import asynccontextmanager
from time import perf_counter
from typing import Any, AsyncIterator, Callable

from fastapi import FastAPI, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse as _JSONResponse
from starlette.concurrency import run_in_threadpool

from sentinel.database.repository import json_safe

from .ingest import app as _agent_ingest_app

from .serve import (
    build_dashboard,
    build_network,
    build_risk,
    build_series,
    build_timeline,
    get_agent,
    get_agents_health,
    get_alerts,
    get_analytics,
    get_anomalies,
    get_dashboard,
    get_devices,
    get_documents,
    get_fleet,
    get_health,
    get_investigations,
    get_logs,
    get_network,
    get_overview,
    get_processes,
    get_rag,
    get_risk,
    get_security,
    get_series,
    get_timeline,
    get_timeseries,
    post_ack_anomaly,
    post_alert_status,
    post_demo_clear,
    post_demo_seed,
    post_device_status,
    post_investigate,
    post_investigate_anomaly,
    post_pairing_code,
    post_rag_answer,
    post_rag_retrieve,
    post_run_cycle,
    post_train_model,
    services,
)

__all__ = ["app", "create_app"]

Handler = Callable[[dict[str, list[str]], dict[str, Any]], Any]

LOG = logging.getLogger("sentinel.api")
_DOCS_PATHS = frozenset({"/docs", "/redoc", "/openapi.json", "/docs/oauth2-redirect"})


def _env_flag(name: str) -> bool:
    value = (os.environ.get(name) or "").strip().lower()
    return bool(value) and value not in {"0", "false", "no", "off"}


def _production_like() -> bool:
    return (
        _env_flag("RENDER")
        or _env_flag("RAILWAY_ENVIRONMENT")
        or (os.environ.get("NODE_ENV") or "").strip().lower() in {"production", "prod"}
        or (os.environ.get("ENVIRONMENT") or "").strip().lower() in {"production", "prod"}
    )


def _error_id() -> str:
    return uuid.uuid4().hex[:12]


def _traceback_text(exc: BaseException) -> str:
    text = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    detail = str(exc)
    return text.replace(detail, "<redacted>") if detail else text


def _finite(value: Any) -> Any:
    """Replace non-finite floats with ``None``.

    Telemetry can legitimately contain NaN/Infinity, which ``json.dumps`` would
    emit as the bare tokens ``NaN``/``Infinity``. Those are invalid JSON and
    ``JSON.parse`` in the browser rejects them, so they are normalised to
    ``null`` before serialisation.
    """
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {k: _finite(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_finite(v) for v in value]
    return value


class JSONResponse(_JSONResponse):
    """Serialise exactly like the original bridge.

    Sentra services return datetimes, numpy scalars, pandas frames and
    ``Decimal`` values, so ``default=str`` is required. This mirrors
    ``sentinel.api.serve``'s ``json.dumps(payload, default=str)`` while also
    guaranteeing strictly valid JSON for the browser.
    """

    def render(self, content: Any) -> bytes:
        return json.dumps(
            json_safe(content),
            default=str,
            ensure_ascii=False,
            allow_nan=False,
        ).encode("utf-8")


def _error_response(
    error_id: str | None = None,
    status_code: int = 500,
    message: str = "Internal server error",
) -> JSONResponse:
    correlation_id = error_id or _error_id()
    return JSONResponse(
        {"ok": False, "error": message, "error_id": correlation_id},
        status_code=status_code,
        headers={"X-Error-Id": correlation_id, "X-Request-Id": correlation_id},
    )


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    """Warm the service graph once so the first request is not slow."""
    try:
        services()
    except Exception:  # pragma: no cover - surfaced per-request instead
        pass
    yield


def _qs(**params: Any) -> dict[str, list[str]]:
    """Adapt FastAPI query parameters to the bridge's ``parse_qs`` shape."""
    out: dict[str, list[str]] = {}
    for key, value in params.items():
        if value is None:
            continue
        out[key] = [str(value)]
    return out


def create_app() -> FastAPI:
    docs_enabled = not _production_like()
    app = FastAPI(
        title="SENTRA AI API",
        version="1.0.0",
        summary="Backend service for the SENTRA AI website.",
        lifespan=lifespan,
        docs_url="/docs" if docs_enabled else None,
        redoc_url=None,
        openapi_url="/openapi.json" if docs_enabled else None,
    )

    # The browser is same-origin: the Next.js route handler at
    # frontend/src/app/api/[...path] fetches this service server-side, so no
    # CORS headers are required for the product to work.
    #
    # CORS is therefore opt-in via SENTRA_CORS_ORIGINS (comma-separated) purely
    # so the API can be poked directly from another origin during development.
    # With no origins configured the middleware is not installed at all.
    cors_origins = [
        origin.strip()
        for origin in (os.environ.get("SENTRA_CORS_ORIGINS") or "").split(",")
        if origin.strip()
    ]
    if cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=cors_origins,
            allow_credentials=False,
            allow_methods=["GET", "POST", "OPTIONS"],
            allow_headers=["*"],
        )

    @app.middleware("http")
    async def request_timing(request: Request, call_next: Any) -> Any:
        started = perf_counter()
        path = request.url.path
        error_id: str | None = None
        status_code = 500
        try:
            if not docs_enabled and (path.rstrip("/") or "/") in _DOCS_PATHS:
                response = _JSONResponse({"detail": "Not Found"}, status_code=404)
            else:
                response = await call_next(request)
            status_code = response.status_code
            error_id = response.headers.get("X-Error-Id") or getattr(
                request.state, "error_id", None
            )
        except Exception as exc:
            error_id = error_id or _error_id()
            LOG.error(
                "request failed: method=%s path=%s error_id=%s\n%s",
                request.method,
                path,
                error_id,
                _traceback_text(exc),
            )
            response = _error_response(error_id)
            status_code = 500
        duration_ms = round((perf_counter() - started) * 1000, 2)
        if status_code >= 500 or duration_ms >= 500:
            LOG.warning(
                json.dumps(
                    {
                        "method": request.method,
                        "path": path,
                        "status": status_code,
                        "duration_ms": duration_ms,
                        "error_id": error_id,
                    }
                )
            )
        elif LOG.isEnabledFor(logging.DEBUG):
            LOG.debug(
                json.dumps(
                    {
                        "method": request.method,
                        "path": path,
                        "status": status_code,
                        "duration_ms": duration_ms,
                        "error_id": error_id,
                    }
                )
            )
        return response

    def route(
        path: str,
        handler: Handler,
        method: str | tuple[str, ...] = "GET",
    ) -> None:
        """Register one handler at one path for one or more HTTP methods."""
        methods = (method,) if isinstance(method, str) else method
        base = path.strip("/").replace("/", "_").replace("-", "_") or "root"

        async def endpoint(
            request: Request,
            window: str | None = Query(default=None),
            device: str | None = Query(default=None),
            limit: int | None = Query(default=None),
        ) -> JSONResponse:
            body: dict[str, Any] = {}
            if "POST" in methods:
                try:
                    body = await request.json()
                except Exception:
                    body = {}
                if not isinstance(body, dict):
                    body = {}
            qs = _qs(window=window, device=device, limit=limit)
            try:
                data = await run_in_threadpool(handler, qs, body)
            except Exception as exc:  # pragma: no cover - defensive
                correlation_id = _error_id()
                request.state.error_id = correlation_id
                LOG.error(
                    "handler failed: method=%s path=%s error_id=%s\n%s",
                    request.method,
                    path,
                    correlation_id,
                    _traceback_text(exc),
                )
                return _error_response(correlation_id)
            return JSONResponse({"ok": True, "data": data}, status_code=200)

        for verb in methods:
            name = f"{verb.lower()}_{base}"
            app.add_api_route(
                path,
                endpoint,
                methods=[verb],
                name=name,
                summary=(handler.__doc__ or "").strip().split("\n")[0] or None,
            )

    # -- Core product surface ------------------------------------------- #
    route("/api/health", get_health)

    @app.get("/api/live", include_in_schema=False)
    def api_live() -> dict[str, Any]:
        return {"ok": True, "data": {"status": "live"}}

    @app.get("/api/ready", include_in_schema=False)
    async def api_ready() -> JSONResponse:
        correlation_id: str | None = None
        try:
            data = await run_in_threadpool(get_health, {}, {})
        except Exception as exc:
            correlation_id = _error_id()
            LOG.error(
                "readiness check failed: path=/api/ready error_id=%s\n%s",
                correlation_id,
                _traceback_text(exc),
            )
            return _error_response(correlation_id, status_code=503, message="Service not ready")
        health = data.get("health") if isinstance(data, dict) else None
        blocking_checks: list[dict[str, Any]] = []
        if isinstance(health, dict):
            checks = health.get("checks")
            if isinstance(checks, list):
                blocking_checks = [
                    check
                    for check in checks
                    if isinstance(check, dict) and str(check.get("name")) != "AI provider"
                ]
        if isinstance(data, dict):
            ready = bool(data.get("ok", True))
            if isinstance(health, dict):
                ready = ready and (
                    all(bool(check.get("ok")) for check in blocking_checks)
                    if blocking_checks
                    else bool(health.get("ok"))
                )
            elif "health" in data:
                ready = False
        else:
            ready = False
        detail: dict[str, Any] = {"status": "ready" if ready else "not_ready", "healthy": ready}
        if isinstance(health, dict) and "checked_at" in health:
            detail["checked_at"] = health["checked_at"]
        if isinstance(health, dict):
            checks = health.get("checks")
            if isinstance(checks, list):
                detail["checks"] = [
                    {
                        "name": str(check.get("name") or "check"),
                        "ok": bool(check.get("ok")),
                        "detail": str(check.get("detail") or "")[:500],
                    }
                    for check in checks
                    if isinstance(check, dict)
                ]
        if ready:
            return JSONResponse({"ok": True, "data": detail}, status_code=200)
        return JSONResponse(
            {"ok": False, "error": "Service not ready", "data": detail}, status_code=503
        )

    route("/api/dashboard", get_dashboard)
    route("/api/devices", get_devices)
    route("/api/metrics", get_series)
    route("/api/series", get_series)
    route("/api/timeseries", get_timeseries)
    route("/api/monitoring", get_dashboard)
    route("/api/overview", get_overview)
    route("/api/anomalies", get_anomalies)
    route("/api/alerts", get_alerts)
    route("/api/processes", get_processes)
    route("/api/network", get_network)
    route("/api/logs", get_logs)
    route("/api/risk", get_risk)
    route("/api/timeline", get_timeline)
    route("/api/analytics", get_analytics)
    route("/api/agents", get_agents_health)
    route("/api/agent", get_agent)
    route("/api/fleet", get_fleet)
    route("/api/security", get_security)
    route("/api/rag", get_rag)
    route("/api/documents", get_documents)

    # -- Investigation (AI) --------------------------------------------- #
    # One path serves both the history and the run action, as specified.
    route("/api/investigation", get_investigations, "GET")
    route("/api/investigation", post_investigate, "POST")
    route("/api/investigations", post_investigate, "POST")
    route("/api/investigate", post_investigate, "POST")
    route("/api/investigate-anomaly", post_investigate_anomaly, "POST")

    # -- RAG ------------------------------------------------------------- #
    route("/api/rag/query", post_rag_answer, "POST")
    route("/api/rag/retrieve", post_rag_retrieve, "POST")
    route("/api/rag-answer", post_rag_answer, "POST")
    route("/api/rag-retrieve", post_rag_retrieve, "POST")

    # -- Mutations ------------------------------------------------------- #
    route("/api/ack-anomaly", post_ack_anomaly, "POST")
    route("/api/anomalies/acknowledge", post_ack_anomaly, "POST")
    route("/api/alert-status", post_alert_status, "POST")
    route("/api/alerts/status", post_alert_status, "POST")
    route("/api/device-status", post_device_status, "POST")
    route("/api/devices/status", post_device_status, "POST")
    route("/api/run-cycle", post_run_cycle, "POST")
    route("/api/train-model", post_train_model, "POST")
    route("/api/pairing-code", post_pairing_code, "POST")
    route("/api/demo/seed", post_demo_seed, "POST")
    route("/api/demo/clear", post_demo_clear, "POST")

    @app.get("/api", include_in_schema=False)
    def api_index() -> dict[str, Any]:
        """Machine-readable endpoint index for the single-URL product."""
        return {
            "ok": True,
            "data": {
                "product": "SENTRA AI",
                "docs": "/docs",
                "endpoints": sorted(
                    r.path
                    for r in app.routes
                    if getattr(r, "path", "").startswith("/api") and r.path != "/api"
                ),
            },
        }

    @app.get("/health", include_in_schema=False)
    def liveness() -> dict[str, Any]:
        """Liveness/readiness probe for the platform (Render/Railway/Fly).

        Always answers 200 so the process is not killed while a dependency is
        briefly unavailable; the payload reports whether the store is actually
        connected so a deploy can assert on it.
        """
        try:
            backend = services()["repo"].health()
            payload = {
                "ok": True,
                "status": "healthy" if backend.connected else "degraded",
                "store": backend.name,
                "mode": backend.mode,
                "latency_ms": round(float(backend.latency_ms), 2),
            }
            if backend.error:
                payload["error"] = backend.error
        except Exception as exc:  # pragma: no cover - defensive
            payload = {"ok": True, "status": "degraded", "error": f"{type(exc).__name__}: {exc}"}
        return payload

    # The agent ingest API (``POST /api/v1/ingest`` and
    # ``POST /api/v1/devices/register``) belongs to the same origin as the
    # product API: operators point ``AGENT_INGEST_URL`` at this service (see the
    # README). It is mounted last so every ``/api/*`` product route registered
    # above takes precedence and the sub-app only ever handles the agent
    # endpoints, which were previously unreachable (404) under ``:app``.
    app.mount("/", _agent_ingest_app, name="agent-ingest")

    return app


app = create_app()
