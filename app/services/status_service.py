"""Applies Meta webhook events: delivery statuses and inbound opt-out replies.

Statuses only move forward (accepted < sent < delivered < read). Each status is
stored once per message, so Meta's retries and duplicates are harmless.
"""
import logging
import uuid
from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.domain import DELIVERY_RANK, Status
from app.models import Notification, OptOut, StatusEvent
from app.services.audit import transition, utcnow
from app.services.phone import phone_hash

log = logging.getLogger(__name__)

_META_STATUSES = {"sent": Status.SENT, "delivered": Status.DELIVERED, "read": Status.READ, "failed": Status.FAILED}
_TIMESTAMP_FIELD = {Status.SENT: "sent_at", Status.DELIVERED: "delivered_at",
                    Status.READ: "read_at", Status.FAILED: "failed_at"}
# Kept from each status object; recipient phone numbers and ids are dropped.
_SAFE_KEYS = ("id", "status", "timestamp", "biz_opaque_callback_data", "pricing")


def _sanitise(status_obj: dict) -> dict:
    safe = {k: status_obj[k] for k in _SAFE_KEYS if k in status_obj}
    if status_obj.get("errors"):
        safe["errors"] = [{"code": e.get("code"), "title": e.get("title")} for e in status_obj["errors"]]
    return safe


class StatusService:
    def __init__(self, sessions: sessionmaker[Session], settings: Settings,
                 clock: Callable[[], datetime] = utcnow):
        self._sessions = sessions
        self._s = settings
        self._now = clock

    def handle(self, payload: dict) -> Counter:
        counts: Counter = Counter()
        for entry in payload.get("entry", []):
            if str(entry.get("id")) != self._s.whatsapp_business_account_id:
                counts["ignored_other_account"] += 1
                continue
            for change in entry.get("changes", []):
                value = change.get("value") or {}
                if change.get("field") != "messages":
                    continue
                if str((value.get("metadata") or {}).get("phone_number_id")) != self._s.whatsapp_phone_number_id:
                    counts["ignored_other_number"] += 1
                    continue
                for status_obj in value.get("statuses", []):
                    counts[self._apply_status(status_obj)] += 1
                for message in value.get("messages", []):
                    counts[self._apply_inbound(message)] += 1
        return counts

    # --- delivery statuses -------------------------------------------------
    def _apply_status(self, obj: dict) -> str:
        wamid, raw_status = obj.get("id"), obj.get("status")
        status = _META_STATUSES.get(raw_status)
        if not wamid or status is None:
            return "ignored_status"
        event_at = datetime.fromtimestamp(int(obj["timestamp"]), UTC) if obj.get("timestamp") else None
        errors = obj.get("errors") or []
        error_code = errors[0].get("code") if errors else None
        now = self._now()

        with self._sessions.begin() as s:
            job = self._find_job(s, wamid, obj.get("biz_opaque_callback_data"))
            stored = s.execute(
                pg_insert(StatusEvent).values(
                    dedupe_key=f"{wamid}:{raw_status}", wamid=wamid,
                    notification_id=job.id if job else None, status=status, error_code=error_code,
                    event_at=event_at, matched=job is not None, payload=_sanitise(obj), received_at=now,
                ).on_conflict_do_nothing(index_elements=["dedupe_key"]).returning(StatusEvent.id)
            ).scalar_one_or_none()
            if stored is None:
                return "duplicate"
            if job is None:
                log.warning("Status %s for unknown message id stored as unmatched", raw_status)
                return "unmatched"
            if job.wamid is None:
                job.wamid = wamid  # resolves a job whose send response was lost
            self._advance(s, job, status, event_at or now, error_code, now)
            return "applied"

    @staticmethod
    def _find_job(s: Session, wamid: str, callback_data: str | None) -> Notification | None:
        job = s.scalars(select(Notification).where(Notification.wamid == wamid).with_for_update()).first()
        if job is None and callback_data:
            try:
                job = s.get(Notification, uuid.UUID(callback_data), with_for_update=True)
            except ValueError:
                return None
        return job

    @staticmethod
    def _advance(s: Session, job: Notification, status: Status, event_at: datetime,
                 error_code: int | None, now: datetime) -> None:
        field = _TIMESTAMP_FIELD[status]
        if getattr(job, field) is None:
            setattr(job, field, event_at)

        if status is Status.FAILED:
            # A failure report never overrides proof of delivery.
            if DELIVERY_RANK.get(job.status, 99) < DELIVERY_RANK[Status.DELIVERED]:
                job.last_error_code = error_code
                transition(s, job, Status.FAILED, now, f"Meta reported failure {error_code}")
            return

        current = DELIVERY_RANK.get(job.status)
        # Positive delivery evidence also overrides an earlier failure.
        if job.status == Status.FAILED or (current is not None and current < DELIVERY_RANK[status]):
            transition(s, job, status, now, "Meta status webhook")

    # --- inbound messages ----------------------------------------------------
    def _apply_inbound(self, message: dict) -> str:
        """Only opt-out keywords are acted on; message content is never stored."""
        if message.get("type") != "text":
            return "ignored_inbound"
        body = ((message.get("text") or {}).get("body") or "").strip().upper()
        sender = message.get("from")
        if body not in self._s.opt_out_words or not sender:
            return "ignored_inbound"
        with self._sessions.begin() as s:
            s.execute(pg_insert(OptOut).values(
                phone_hash=phone_hash(sender, self._s.phone_hash_key), source="WHATSAPP_REPLY",
                opted_out_at=self._now(),
            ).on_conflict_do_nothing())
        log.info("Opt-out recorded from an inbound WhatsApp reply")
        return "opt_out"
