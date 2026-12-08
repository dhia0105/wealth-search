import logging

from fastapi import APIRouter, Request, Response, status
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app.deps import IngestionQueueDep, SessionDep, SettingsDep
from app.observability import render_metrics

logger = logging.getLogger(__name__)
router = APIRouter(tags=["health"])


@router.get("/health/live")
def live() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/health/ready")
def ready(session: SessionDep, queue: IngestionQueueDep, settings: SettingsDep) -> JSONResponse:
    checks: dict[str, str] = {}
    try:
        session.execute(text("SELECT 1"))
        checks["database"] = "ok"
    except SQLAlchemyError:
        logger.exception("Readiness check: database unavailable")
        checks["database"] = "unavailable"
    if settings.ingestion_mode == "queue":
        # Reported, but not required: without the queue, search still works and uploads are
        # stored as 'pending' and re-queued later. Taking the API out of rotation would be worse.
        checks["queue"] = "ok" if queue.is_healthy() else "unavailable"

    healthy = checks["database"] == "ok"
    return JSONResponse(
        {"status": "ok" if healthy else "unavailable", "checks": checks},
        status_code=status.HTTP_200_OK if healthy else status.HTTP_503_SERVICE_UNAVAILABLE,
    )


@router.get("/metrics", include_in_schema=False)
def metrics(request: Request) -> Response:
    if not request.app.state.settings.metrics_enabled:
        return Response(status_code=status.HTTP_404_NOT_FOUND)
    body, content_type = render_metrics()
    return Response(body, media_type=content_type)
