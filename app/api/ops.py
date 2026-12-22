"""Health check and an operations summary (queue backlog, failures, unknown outcomes)."""
import hmac
from datetime import timedelta

from fastapi import APIRouter, Depends, Header, HTTPException
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings, get_settings
from app.database import session_factory
from app.domain import Status
from app.models import AlertSyncState, Notification
from app.services.audit import utcnow

router = APIRouter()


@router.get("/health")
def health(sessions: sessionmaker[Session] = Depends(session_factory)) -> dict:
    with sessions() as s:
        s.execute(text("SELECT 1"))
    return {"status": "ok"}


@router.get("/ops/summary")
def summary(x_ops_key: str = Header(default=""), settings: Settings = Depends(get_settings),
            sessions: sessionmaker[Session] = Depends(session_factory)) -> dict:
    if not settings.ops_api_key or not hmac.compare_digest(x_ops_key, settings.ops_api_key):
        raise HTTPException(404)
    now = utcnow()
    with sessions() as s:
        by_status = dict(s.execute(select(Notification.status, func.count()).group_by(Notification.status)).all())
        oldest_pending = s.scalar(select(func.min(Notification.next_attempt_at))
                                  .where(Notification.status == Status.PENDING))
        unknown_for_review = s.scalar(select(func.count()).where(
            Notification.status == Status.UNKNOWN,
            Notification.updated_at < now - timedelta(minutes=settings.unknown_review_minutes)))
        failures_24h = dict(s.execute(
            select(Notification.last_error_code, func.count())
            .where(Notification.status == Status.FAILED, Notification.failed_at >= now - timedelta(days=1))
            .group_by(Notification.last_error_code)).all())
        checkpoints = {row.source: {"cursor": row.cursor, "updated_at": row.updated_at.isoformat()}
                       for row in s.scalars(select(AlertSyncState))}
    return {
        "sending_enabled": settings.whatsapp_sending_enabled,
        "restricted_to_test_recipients": settings.whatsapp_restrict_to_test_recipients,
        "missing_settings": {
            "alerts": settings.missing_alert_settings(),
            "sending": settings.missing_sending_settings(),
            "webhooks": settings.missing_webhook_settings(),
        },
        "jobs_by_status": by_status,
        "oldest_due_pending_seconds": (now - oldest_pending).total_seconds() if oldest_pending else None,
        "unknown_needing_review": unknown_for_review,
        "failures_last_24h_by_error_code": {str(k): v for k, v in failures_24h.items()},
        "checkpoints": checkpoints,
    }
