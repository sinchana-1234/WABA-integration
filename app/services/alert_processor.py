"""Turns new Glixify alerts into notification jobs.

Per alert, one transaction records the alert and creates its jobs, so a crash can
never leave an alert half-processed. The unique key on (source, source_alert_id)
makes re-reading an alert harmless.
"""
import logging
import uuid
from collections.abc import Callable
from datetime import datetime, timedelta

from sqlalchemy import exists, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.domain import LIVE_STATUSES, AlertDecision, SkipReason, Status
from app.integrations.alert_source import AlertSource, SourceAlert
from app.models import AlertSyncState, Notification, ProcessedAlert
from app.services.audit import transition, utcnow
from app.services.phone import last4
from app.services.recipient_service import Candidate, RecipientService
from app.services.template_service import TemplateService

log = logging.getLogger(__name__)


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

    def run_once(self, source: AlertSource) -> int:
        """Process every alert after the checkpoint. Returns how many were new."""
        with self._sessions.begin() as s:
            state = s.get(AlertSyncState, source.name)
            if state is None:
                # First start: begin after the newest existing alert so history is never sent.
                mark = source.high_water_mark()
                s.execute(pg_insert(AlertSyncState).values(source=source.name, cursor=mark, baseline_cursor=mark,
                                                           updated_at=self._now()).on_conflict_do_nothing())
                log.info("First start for source %s: checkpoint set to %s, history skipped", source.name, mark)
                return 0
            cursor, baseline = state.cursor, state.baseline_cursor

        new_alerts = 0
        while True:
            page = source.fetch_after(cursor, baseline, self._s.alert_page_size)
            for alert in page.alerts:
                new_alerts += self.process_alert(source.name, alert)
            with self._sessions.begin() as s:
                state = s.get(AlertSyncState, source.name)
                state.cursor, state.updated_at = page.next_cursor, self._now()
            moved = page.next_cursor != cursor
            cursor = page.next_cursor
            if not page.has_more or not moved:
                return new_alerts

    def process_alert(self, source_name: str, alert: SourceAlert) -> bool:
        now = self._now()
        decision = self._decide(alert, now)
        with self._sessions.begin() as s:
            inserted_id = s.execute(
                pg_insert(ProcessedAlert).values(
                    source=source_name, source_alert_id=alert.source_alert_id, patient_id=alert.patient_id,
                    glucose_level=alert.glucose_level or None, glucose_value=alert.glucose_value,
                    alert_created_at=alert.alert_created_at, recorded_doctor_id=alert.recorded_doctor_id,
                    recorded_dha_id=alert.recorded_dha_id, decision=decision, first_seen_at=now,
                ).on_conflict_do_nothing(constraint="uq_processed_alert_source_id").returning(ProcessedAlert.id)
            ).scalar_one_or_none()
            if inserted_id is None:
                return False  # already processed earlier
            if decision is not AlertDecision.ELIGIBLE:
                log.info("Alert %s not notified: %s", alert.source_alert_id, decision)
                return True
            expires_at = alert.alert_created_at + timedelta(minutes=self._s.alert_max_age_minutes)
            for candidate in self._recipients.candidates(alert.patient_id):
                self._create_job(s, inserted_id, alert, candidate, now, expires_at)
        return True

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
        elif reason is None:
            reason = SkipReason.TEMPLATE_NOT_CONFIGURED

        job.skip_reason = reason
        s.add(job)
        transition(s, job, Status.SKIPPED if reason else Status.PENDING, now, reason)
