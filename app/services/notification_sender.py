"""The notification worker: claims due jobs, re-checks them, sends (or dry-runs) and records the outcome.

Order of operations is what makes a lost response detectable: the job is saved as
SUBMITTING before Meta is called. If the worker dies after that, the job becomes
UNKNOWN and is never resent automatically.
"""
import logging
import random
import time
import uuid
from collections.abc import Callable
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.domain import Role, SkipReason, Status
from app.integrations.alert_source import SourceAlert
from app.integrations.whatsapp_client import SendOutcome, WhatsAppClient
from app.models import Notification, ProcessedAlert
from app.services.audit import transition, utcnow
from app.services.phone import last4
from app.services.recipient_service import RecipientService
from app.services.template_service import TemplateService

log = logging.getLogger(__name__)


class NotificationSender:
    def __init__(self, sessions: sessionmaker[Session], recipients: RecipientService,
                 templates: TemplateService, client: WhatsAppClient | None, settings: Settings,
                 clock: Callable[[], datetime] = utcnow, sleep: Callable[[float], None] = time.sleep,
                 rng: random.Random | None = None):
        if settings.job_lease_seconds <= 2 * settings.whatsapp_http_timeout_seconds:
            raise ValueError("JOB_LEASE_SECONDS must be more than twice WHATSAPP_HTTP_TIMEOUT_SECONDS")
        if settings.whatsapp_sending_enabled:
            missing = settings.missing_sending_settings()
            if missing or client is None:
                raise ValueError(f"Sending is enabled but these settings are missing: {', '.join(missing)}")
        self._sessions = sessions
        self._recipients = recipients
        self._templates = templates
        self._client = client
        self._s = settings
        self._now = clock
        self._sleep = sleep
        self._rng = rng or random.Random()
        self._paused_until: datetime | None = None
        self._next_send = 0.0

    # --- worker loop step ------------------------------------------------
    def run_once(self) -> int:
        self.recover_stale()
        claimed = self.claim()
        for job_id in claimed:
            try:
                self.process(job_id)
            except Exception:
                # The job keeps its lease and is recovered after it expires.
                log.exception("Unexpected error processing notification %s", job_id)
        return len(claimed)

    def recover_stale(self) -> None:
        """Jobs whose worker stopped mid-way: before Meta was called they go back to the
        queue; after Meta was called the outcome is unknown."""
        now = self._now()
        with self._sessions.begin() as s:
            stale = s.scalars(
                select(Notification)
                .where(Notification.status.in_([Status.IN_PROGRESS, Status.SUBMITTING]),
                       Notification.lease_expires_at < now)
                .with_for_update(skip_locked=True)
            ).all()
            for job in stale:
                job.lease_expires_at = None
                if job.status == Status.IN_PROGRESS:
                    transition(s, job, Status.PENDING, now, "worker lease expired before sending")
                else:
                    transition(s, job, Status.UNKNOWN, now, "worker stopped after submitting; outcome unknown")

    def claim(self) -> list[uuid.UUID]:
        now = self._now()
        if self._paused_until and now < self._paused_until:
            return []
        with self._sessions.begin() as s:
            jobs = s.scalars(
                select(Notification)
                .where(Notification.status == Status.PENDING, Notification.next_attempt_at <= now)
                .order_by(Notification.next_attempt_at)
                .limit(self._s.worker_batch_size)
                .with_for_update(skip_locked=True)
            ).all()
            for job in jobs:
                job.lease_expires_at = now + timedelta(seconds=self._s.job_lease_seconds)
                transition(s, job, Status.IN_PROGRESS, now)
            return [job.id for job in jobs]

    # --- one job -------------------------------------------------------------
    def process(self, job_id: uuid.UUID) -> None:
        now = self._now()
        with self._sessions.begin() as s:
            job = s.get(Notification, job_id, with_for_update=True)  # recovery skips locked jobs
            if job.status != Status.IN_PROGRESS:
                return
            if now >= job.expires_at:
                job.lease_expires_at = None
                transition(s, job, Status.EXPIRED, now, "too old to send")
                return
            role = Role(job.recipient_role)
            check = self._recipients.check(s, job.patient_id, job.recipient_user_id, role)
            if not check.ok:
                self._skip(s, job, check.skip_reason, now)
                return
            spec = self._templates.get(job.glucose_level, role)
            if spec is None:
                self._skip(s, job, SkipReason.TEMPLATE_NOT_CONFIGURED, now)
                return

            alert = self._alert_for(s, job, spec)
            if self._templates.missing_values(spec, alert):
                self._skip(s, job, SkipReason.TEMPLATE_VALUE_MISSING, now)
                return
            components = self._templates.components(spec, alert)
            job.template_name, job.template_language = spec.name, spec.language
            job.phone_last4 = last4(check.phone_digits)
            job.consent_reference, job.disclosure_reference = check.consent_reference, check.disclosure_reference

            if not self._s.whatsapp_sending_enabled:
                job.lease_expires_at = None
                transition(s, job, Status.DRY_RUN, now,
                           f"sending disabled; would send {spec.name} ({spec.language}) "
                           f"with {len(spec.body_parameters)} body parameter(s)")
                return

            job.attempt_count += 1
            job.submitted_at = now
            job.lease_expires_at = now + timedelta(seconds=self._s.job_lease_seconds)
            transition(s, job, Status.SUBMITTING, now, f"attempt {job.attempt_count}")
            to_digits = check.phone_digits

        self._throttle()
        outcome = self._client.send_template(to_digits, spec.name, spec.language, components, str(job_id))
        self._record(job_id, outcome)

    def _record(self, job_id: uuid.UUID, outcome: SendOutcome) -> None:
        now = self._now()
        with self._sessions.begin() as s:
            job = s.get(Notification, job_id, with_for_update=True)
            job.lease_expires_at = None
            if outcome.kind == "accepted":
                job.wamid = job.wamid or outcome.wamid
                job.accepted_at = job.accepted_at or now
            if job.status not in (Status.SUBMITTING, Status.UNKNOWN):
                # A Meta webhook already reported sent, delivered, read or failed for this job.
                # That evidence wins: no state change and no retry.
                log.info("Send result %s for %s ignored; webhook already set %s", outcome.kind, job_id, job.status)
                return
            job.last_error_code = outcome.error_code
            job.last_error_detail = outcome.detail

            if outcome.kind == "accepted":
                transition(s, job, Status.ACCEPTED, now)
            elif outcome.kind == "unknown":
                transition(s, job, Status.UNKNOWN, now, outcome.detail)
            elif outcome.kind == "permanent":
                job.failed_at = now
                transition(s, job, Status.FAILED, now, outcome.detail)
            else:  # retryable or auth
                if outcome.kind == "auth":
                    self._paused_until = now + timedelta(seconds=self._s.auth_failure_pause_seconds)
                self._schedule_retry(s, job, outcome, now)

    def _schedule_retry(self, s: Session, job: Notification, outcome: SendOutcome, now: datetime) -> None:
        if job.attempt_count >= self._s.max_send_attempts:
            job.failed_at = now
            transition(s, job, Status.FAILED, now, f"retries exhausted; last error {outcome.detail}")
            return
        delay = self.backoff_seconds(job.attempt_count)
        if outcome.kind == "auth":
            delay = max(delay, self._s.auth_failure_pause_seconds)
        next_at = now + timedelta(seconds=delay)
        if next_at >= job.expires_at:
            transition(s, job, Status.EXPIRED, now, f"would expire before retry; last error {outcome.detail}")
            return
        job.next_attempt_at = next_at
        transition(s, job, Status.PENDING, now, f"retry in {delay:.0f}s; {outcome.detail}")

    def backoff_seconds(self, attempt: int) -> float:
        """Exponential backoff with jitter: half fixed, half random."""
        ceiling = min(self._s.retry_max_seconds, self._s.retry_base_seconds * 2 ** (attempt - 1))
        return ceiling / 2 + self._rng.uniform(0, ceiling / 2)

    # --- helpers ---------------------------------------------------------------
    def _alert_for(self, s: Session, job: Notification, spec) -> SourceAlert:
        pa = s.get(ProcessedAlert, job.processed_alert_id)
        needs_name = any(p.source == "patient_name" for p in spec.body_parameters)
        return SourceAlert(source_alert_id=pa.source_alert_id, patient_id=pa.patient_id,
                           glucose_level=pa.glucose_level, alert_created_at=pa.alert_created_at,
                           glucose_value=pa.glucose_value, alert_threshold=pa.alert_threshold,
                           # Read fresh from Glixify just before sending; never stored.
                           patient_name=self._recipients.patient_name(pa.patient_id) if needs_name else None)

    def _skip(self, s: Session, job: Notification, reason: SkipReason, now: datetime) -> None:
        job.skip_reason = reason
        job.lease_expires_at = None
        transition(s, job, Status.SKIPPED, now, f"re-check before sending: {reason}")

    def _throttle(self) -> None:
        """Account-wide send rate limit for this worker process."""
        interval = 1.0 / self._s.whatsapp_max_sends_per_second
        wait = self._next_send - time.monotonic()
        if wait > 0:
            self._sleep(wait)
        self._next_send = max(time.monotonic(), self._next_send) + interval
