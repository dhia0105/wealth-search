"""Request IDs, structured logging, Prometheus metrics and optional OpenTelemetry tracing."""

import hashlib
import hmac
import json
import logging
import os
import re
import time
import uuid
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any

from prometheus_client import (
    CONTENT_TYPE_LATEST,
    REGISTRY,
    CollectorRegistry,
    Counter,
    Histogram,
    generate_latest,
    multiprocess,
)
from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

request_id_var: ContextVar[str | None] = ContextVar("request_id", default=None)
client_ip_var: ContextVar[str | None] = ContextVar("client_ip", default=None)
# The client IP as stored in the audit log (keyed hash), or None.
client_ip_hash_var: ContextVar[str | None] = ContextVar("client_ip_hash", default=None)

_VALID_REQUEST_ID = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_STANDARD_RECORD_FIELDS = set(vars(logging.makeLogRecord({}))) | {"message", "asctime"}

logger = logging.getLogger(__name__)
access_logger = logging.getLogger("app.access")

HTTP_REQUESTS = Counter(
    "http_requests_total", "HTTP requests handled", ["method", "route", "status"]
)
HTTP_LATENCY = Histogram(
    "http_request_duration_seconds", "HTTP request duration", ["method", "route"]
)
SEARCH_RESULTS = Histogram(
    "search_results_returned",
    "Number of results returned per search",
    buckets=(0, 1, 2, 5, 10, 20, 50, 100),
)
INGESTION_JOBS = Counter(
    "ingestion_jobs_total", "Document ingestion attempts by outcome", ["outcome"]
)
INGESTION_DURATION = Histogram(
    "ingestion_duration_seconds",
    "Time to chunk, embed and summarise one document",
    buckets=(0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60, 120, 300),
)


def _trace_id() -> str | None:
    from opentelemetry import trace

    context = trace.get_current_span().get_span_context()
    return format(context.trace_id, "032x") if context.is_valid else None


class JsonFormatter(logging.Formatter):
    """One JSON object per line; extra={...} fields become top-level keys."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, UTC).isoformat(
                timespec="milliseconds"
            ),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        if request_id := request_id_var.get():
            payload["request_id"] = request_id
        if trace_id := _trace_id():
            payload["trace_id"] = trace_id
        for key, value in vars(record).items():
            if key not in _STANDARD_RECORD_FIELDS and not key.startswith("_"):
                payload[key] = value
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, default=str)


class TextFormatter(logging.Formatter):
    def __init__(self) -> None:
        super().__init__("%(asctime)s %(levelname)s [%(name)s] [%(request_id)s] %(message)s")

    def format(self, record: logging.LogRecord) -> str:
        record.request_id = request_id_var.get() or "-"
        return super().format(record)


def configure_logging(level: str, log_format: str) -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter() if log_format == "json" else TextFormatter())
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level.upper())
    # Route uvicorn's own loggers through the same handler and format.
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        logger = logging.getLogger(name)
        logger.handlers.clear()
        logger.propagate = True


def render_metrics() -> tuple[bytes, str]:
    # With several uvicorn workers, each process writes its metrics to PROMETHEUS_MULTIPROC_DIR.
    if os.environ.get("PROMETHEUS_MULTIPROC_DIR"):
        registry = CollectorRegistry()
        multiprocess.MultiProcessCollector(registry)
        return generate_latest(registry), CONTENT_TYPE_LATEST
    return generate_latest(REGISTRY), CONTENT_TYPE_LATEST


def pseudonymise_ip(ip: str | None, key: str | None) -> str | None:
    """Keyed hash of an IP address (HMAC-SHA256): the same IP always gives the same value,
    so activity can be correlated, but the address cannot be read back without the key.
    Without a key no IP is stored at all."""
    if not ip or not key:
        return None
    return hmac.new(key.encode(), ip.encode(), hashlib.sha256).hexdigest()


class RequestContextMiddleware:
    """Assigns a request ID, records metrics and writes one access log line per request.

    Pure ASGI (not BaseHTTPMiddleware) so context variables reach the endpoint unchanged.
    The access log contains the path but never the query string, which may hold personal data.
    """

    def __init__(self, app: ASGIApp, audit_ip_key: str | None = None) -> None:
        self.app = app
        self.audit_ip_key = audit_ip_key

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        incoming = Headers(scope=scope).get("x-request-id", "")
        request_id = incoming if _VALID_REQUEST_ID.match(incoming) else uuid.uuid4().hex
        client = scope.get("client")
        id_token = request_id_var.set(request_id)
        ip = client[0] if client else None
        ip_token = client_ip_var.set(ip)
        ip_hash_token = client_ip_hash_var.set(pseudonymise_ip(ip, self.audit_ip_key))
        status_code = 500
        response_started = False
        start = time.perf_counter()

        async def send_with_request_id(message: Message) -> None:
            nonlocal status_code, response_started
            if message["type"] == "http.response.start":
                status_code = message["status"]
                response_started = True
                MutableHeaders(scope=message).append("X-Request-ID", request_id)
            await send(message)

        try:
            await self.app(scope, receive, send_with_request_id)
        except Exception:
            # Handled here (not by Starlette's outer error middleware) so the log line and
            # the 500 response both carry the request ID.
            logger.exception("Unhandled error", extra={"path": scope["path"]})
            if response_started:
                raise
            await JSONResponse({"detail": "Internal server error"}, status_code=500)(
                scope, receive, send_with_request_id
            )
        finally:
            duration = time.perf_counter() - start
            route = scope.get("route")
            route_path = getattr(route, "path", "unmatched")
            HTTP_REQUESTS.labels(scope["method"], route_path, str(status_code)).inc()
            HTTP_LATENCY.labels(scope["method"], route_path).observe(duration)
            quiet = route_path.startswith(("/health", "/metrics"))
            access_logger.log(
                logging.DEBUG if quiet else logging.INFO,
                "request completed",
                extra={
                    "method": scope["method"],
                    "path": scope["path"],
                    "status": status_code,
                    "duration_ms": round(duration * 1000, 1),
                },
            )
            request_id_var.reset(id_token)
            client_ip_var.reset(ip_token)
            client_ip_hash_var.reset(ip_hash_token)


_tracing_configured = False


def tracing_enabled() -> bool:
    return bool(os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT")) and (
        os.environ.get("OTEL_SDK_DISABLED", "").lower() != "true"
    )


def is_probe_request(scope: Scope) -> bool:
    return scope.get("path", "").startswith(("/health", "/metrics"))


def setup_tracing(service_name: str) -> None:
    """Export traces over OTLP/HTTP when OTEL_EXPORTER_OTLP_ENDPOINT is set.

    FastAPI creates request spans on its own once a tracer provider exists.
    """
    global _tracing_configured
    if _tracing_configured:
        return
    _tracing_configured = True

    from opentelemetry import trace
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    resource = Resource.create({"service.name": os.environ.get("OTEL_SERVICE_NAME", service_name)})
    provider = TracerProvider(resource=resource)
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    trace.set_tracer_provider(provider)
