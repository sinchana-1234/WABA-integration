"""Tables in the service's own PostgreSQL database.

Glixify data (patients, care teams, alerts, consent) is never copied here: only
IDs, decisions, delivery states and an audit trail. Phone numbers are not stored;
only their last four digits (audit) and keyed hashes (opt-outs).
"""
import uuid
from datetime import datetime

from sqlalchemy import (BigInteger, Boolean, DateTime, Float, ForeignKey, Index, Integer,
                        String, UniqueConstraint, func, text)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class ProcessedAlert(Base):
    """One row per Glixify alert seen; the unique key is what prevents double processing."""
    __tablename__ = "processed_alerts"
    __table_args__ = (UniqueConstraint("source", "source_alert_id", name="uq_processed_alert_source_id"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    source: Mapped[str] = mapped_column(String(20))
    source_alert_id: Mapped[str] = mapped_column(String(64))
    patient_id: Mapped[int] = mapped_column(BigInteger)
    glucose_level: Mapped[str | None] = mapped_column(String(32))
    glucose_value: Mapped[float | None] = mapped_column(Float)  # only used if an approved template includes it
    alert_threshold: Mapped[float | None] = mapped_column(Float)  # mg/dL threshold sent by the Glixify backend
    alert_created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    recorded_doctor_id: Mapped[int | None] = mapped_column(BigInteger)
    recorded_dha_id: Mapped[int | None] = mapped_column(BigInteger)
    decision: Mapped[str] = mapped_column(String(32))
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    # Resubmissions of this alert ID with different details (rejected; the first submission stands).
    conflict_count: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    last_conflict_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_conflict_fields: Mapped[str | None] = mapped_column(String(100))  # field names only, never values


class Notification(Base):
    """One WhatsApp job per alert and recipient (also the persistent queue)."""
    __tablename__ = "whatsapp_notifications"
    __table_args__ = (
        # One job per alert and person, and one "missing role" record per alert and role.
        Index("uq_notification_alert_recipient", "processed_alert_id", "recipient_user_id",
              unique=True, postgresql_where=text("recipient_user_id IS NOT NULL")),
        Index("uq_notification_alert_missing_role", "processed_alert_id", "recipient_role",
              unique=True, postgresql_where=text("recipient_user_id IS NULL")),
        Index("ix_notification_queue", "status", "next_attempt_at"),
        Index("ix_notification_cooldown", "recipient_user_id", "patient_id", "glucose_level", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    processed_alert_id: Mapped[int] = mapped_column(ForeignKey("processed_alerts.id"))
    patient_id: Mapped[int] = mapped_column(BigInteger)
    glucose_level: Mapped[str] = mapped_column(String(32))
    recipient_user_id: Mapped[int | None] = mapped_column(BigInteger)
    recipient_role: Mapped[str] = mapped_column(String(10))
    status: Mapped[str] = mapped_column(String(16))
    skip_reason: Mapped[str | None] = mapped_column(String(40))
    template_name: Mapped[str | None] = mapped_column(String(100))
    template_language: Mapped[str | None] = mapped_column(String(15))
    phone_last4: Mapped[str | None] = mapped_column(String(4))
    consent_reference: Mapped[str | None] = mapped_column(String(100))
    disclosure_reference: Mapped[str | None] = mapped_column(String(100))
    wamid: Mapped[str | None] = mapped_column(String(128), unique=True)
    attempt_count: Mapped[int] = mapped_column(Integer, default=0)
    next_attempt_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_error_code: Mapped[int | None] = mapped_column(Integer)
    last_error_detail: Mapped[str | None] = mapped_column(String(300))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    failed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class NotificationEvent(Base):
    """Audit trail: every state change of every job, with the reason."""
    __tablename__ = "notification_events"
    __table_args__ = (Index("ix_notification_event_notification", "notification_id"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    notification_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("whatsapp_notifications.id"))
    from_status: Mapped[str | None] = mapped_column(String(16))
    to_status: Mapped[str] = mapped_column(String(16))
    detail: Mapped[str | None] = mapped_column(String(300))
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class StatusEvent(Base):
    """Raw (sanitised) Meta status webhooks, stored once per message id and status."""
    __tablename__ = "whatsapp_status_events"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    dedupe_key: Mapped[str] = mapped_column(String(200), unique=True)
    wamid: Mapped[str] = mapped_column(String(128), index=True)
    notification_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("whatsapp_notifications.id"))
    status: Mapped[str] = mapped_column(String(16))
    error_code: Mapped[int | None] = mapped_column(Integer)
    event_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    matched: Mapped[bool] = mapped_column(Boolean)
    payload: Mapped[dict] = mapped_column(JSONB)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class OptOut(Base):
    """Numbers that replied with an opt-out keyword, stored as keyed hashes."""
    __tablename__ = "whatsapp_opt_outs"

    phone_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    source: Mapped[str] = mapped_column(String(20))
    opted_out_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
