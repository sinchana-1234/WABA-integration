"""Every job state change goes through here, so the audit trail is complete."""
from datetime import UTC, datetime

from sqlalchemy.orm import Session

from app.domain import Status
from app.models import CampaignRecipient, CampaignRecipientEvent, Notification, NotificationEvent


def utcnow() -> datetime:
    return datetime.now(UTC)


def transition(session: Session, job: Notification | CampaignRecipient, to: Status, now: datetime,
               detail: str | None = None) -> None:
    previous = job.status
    job.status = to
    job.updated_at = now
    entry = dict(from_status=previous, to_status=to, detail=detail[:300] if detail else None, at=now)
    if isinstance(job, CampaignRecipient):
        session.add(CampaignRecipientEvent(campaign_recipient_id=job.id, **entry))
    else:
        session.add(NotificationEvent(notification_id=job.id, **entry))