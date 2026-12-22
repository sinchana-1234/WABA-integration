"""Every job state change goes through here, so the audit trail is complete."""
from datetime import UTC, datetime

from sqlalchemy.orm import Session

from app.domain import Status
from app.models import Notification, NotificationEvent


def utcnow() -> datetime:
    return datetime.now(UTC)


def transition(session: Session, n: Notification, to: Status, now: datetime, detail: str | None = None) -> None:
    previous = n.status
    n.status = to
    n.updated_at = now
    session.add(NotificationEvent(
        notification_id=n.id, from_status=previous, to_status=to,
        detail=detail[:300] if detail else None, at=now,
    ))
