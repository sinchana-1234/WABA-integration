"""Turns each Glixify alert into notification jobs.

Per alert, one transaction records the alert and creates its jobs, so a crash can
never leave an alert half-processed, and the caller is answered only after the
commit. The unique key on (source, source_alert_id) makes a resubmitted alert
harmless: an identical one is a duplicate, a different one is a recorded conflict.
"""
import logging
import uuid
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta

from sqlalchemy import exists, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.domain import LIVE_STATUSES, AlertDecision, IntakeOutcome, SkipReason, Status
from app.integrations.alert_source import SourceAlert
from app.models import Notification, ProcessedAlert
from app.services.audit import transition, utcnow
from app.services.phone import last4
from app.services.recipient_service import Candidate, RecipientService
from app.services.template_service import TemplateService

log = logging.getLogger(__name__)

SOURCE = "glixify_backend"   # processed_alerts.source for alerts sent by the Glixify backend

# The details that must match when the same alert ID is submitted again.
_COMPARED = {"patient_user_id": "patient_id", "glucose_level": "glucose_level",
             "glucose_value": "glucose_value", "alert_created_at": "alert_created_at",
             "alert_threshold": "alert_threshold"}


@dataclass(frozen=True)
class IntakeResult:
    outcome: IntakeOutcome
    conflicting_fields: tuple[str, ...] = ()


class AlertProcessor:
    def __init__(self, sessions: sessionmaker[Session], recipients: RecipientService,
                 templates: TemplateService, settings: Settings,
                 clock: Callable[[], datetime] = utcnow):
        missing = settings.missing_alert_settings()
        if missing:
            raise ValueError(f"Alert processing needs these settings: {', '.join(missing)}")
        self._sessions = sessions
        self._recipients = recipients
        self._templates = templates
        self._s = settings
        self._now = clock

    def now(self) -> datetime:
        return self._now()

    def process_alert(self, alert: SourceAlert) -> IntakeResult:
        now = self._now()
        decision = self._decide(alert, now)
        with self._sessions.begin() as s:
            inserted_id = s.execute(
                pg_insert(ProcessedAlert).values(
                    source=SOURCE, source_alert_id=alert.source_alert_id, patient_id=alert.patient_id,
                    glucose_level=alert.glucose_level or None, glucose_value=alert.glucose_value,
                    alert_threshold=alert.alert_threshold,
                    alert_created_at=alert.alert_created_at, recorded_doctor_id=alert.recorded_doctor_id,
                    recorded_dha_id=alert.recorded_dha_id, decision=decision, first_seen_at=now,
                ).on_conflict_do_nothing(constraint="uq_processed_alert_source_id").returning(ProcessedAlert.id)
            ).scalar_one_or_none()
            if inserted_id is None:
                return self._resubmitted(s, alert, now)
            if decision is not AlertDecision.ELIGIBLE:
                log.info("Alert %s not notified: %s", alert.source_alert_id, decision)
                return IntakeResult(IntakeOutcome.ACCEPTED)
            expires_at = alert.alert_created_at + timedelta(minutes=self._s.alert_max_age_minutes)
            # Read now only to check that every template value is available; never stored.
            alert = replace(alert, patient_name=self._recipients.patient_name(alert.patient_id))
            for candidate in self._recipients.candidates(alert.patient_id):
                self._create_job(s, inserted_id, alert, candidate, now, expires_at)
        return IntakeResult(IntakeOutcome.ACCEPTED)

    def _resubmitted(self, s: Session, alert: SourceAlert, now: datetime) -> IntakeResult:
        """The alert ID is already stored: identical details are a duplicate; different ones are
        rejected and counted, and the first submission stands."""
        stored = s.scalars(select(ProcessedAlert).where(
            ProcessedAlert.source == SOURCE, ProcessedAlert.source_alert_id == alert.source_alert_id,
        ).with_for_update()).one()
        received = {"patient_id": alert.patient_id, "glucose_level": alert.glucose_level or None,
                    "glucose_value": alert.glucose_value, "alert_created_at": alert.alert_created_at,
                    "alert_threshold": alert.alert_threshold}
        differing = tuple(name for name, column in _COMPARED.items()
                          if getattr(stored, column) != received[column])
        if not differing:
            return IntakeResult(IntakeOutcome.DUPLICATE)
        stored.conflict_count += 1
        stored.last_conflict_at = now
        stored.last_conflict_fields = ",".join(differing)
        log.warning("Alert %s resubmitted with different %s; rejected, first submission kept",
                    alert.source_alert_id, ", ".join(differing))
        return IntakeResult(IntakeOutcome.CONFLICT, differing)

    def _decide(self, alert: SourceAlert, now: datetime) -> AlertDecision:
        if not alert.glucose_level:
            return AlertDecision.LEVEL_MISSING
        if alert.glucose_level not in self._s.eligible_levels:
            return AlertDecision.LEVEL_NOT_ELIGIBLE
        if now - alert.alert_created_at > timedelta(minutes=self._s.alert_max_age_minutes):
            return AlertDecision.EXPIRED
        return AlertDecision.ELIGIBLE

    def _in_cooldown(self, s: Session, user_id: int, alert: SourceAlert, now: datetime) -> bool:
        if self._s.repeat_cooldown_minutes == 0:
            return False  # every eligible alert is sent
        since = now - timedelta(minutes=self._s.repeat_cooldown_minutes)
        return s.scalar(select(exists().where(
            Notification.recipient_user_id == user_id,
            Notification.patient_id == alert.patient_id,
            Notification.glucose_level == alert.glucose_level,
            Notification.status.in_(LIVE_STATUSES),
            Notification.created_at >= since,
        )))

    def _create_job(self, s: Session, processed_alert_id: int, alert: SourceAlert,
                    candidate: Candidate, now: datetime, expires_at: datetime) -> None:
        job = Notification(
            id=uuid.uuid4(), processed_alert_id=processed_alert_id, patient_id=alert.patient_id,
            glucose_level=alert.glucose_level, recipient_user_id=candidate.user_id,
            recipient_role=candidate.role, attempt_count=0, next_attempt_at=now,
            expires_at=expires_at, created_at=now, updated_at=now,
        )
        reason = candidate.missing_reason
        if reason is None and self._in_cooldown(s, candidate.user_id, alert, now):
            reason = SkipReason.COOLDOWN
        if reason is None:
            check = self._recipients.check(s, alert.patient_id, candidate.user_id, candidate.role)
            reason = check.skip_reason
            if check.ok:
                job.phone_last4 = last4(check.phone_digits)
                job.consent_reference = check.consent_reference
                job.disclosure_reference = check.disclosure_reference
        spec = self._templates.get(alert.glucose_level, candidate.role)
        if spec:
            job.template_name, job.template_language = spec.name, spec.language
            if reason is None and self._templates.missing_values(spec, alert):
                reason = SkipReason.TEMPLATE_VALUE_MISSING
        elif reason is None:
            reason = SkipReason.TEMPLATE_NOT_CONFIGURED

        job.skip_reason = reason
        s.add(job)
        transition(s, job, Status.SKIPPED if reason else Status.PENDING, now, reason)
