"""The campaign worker: starts due campaigns, sends (or dry-runs) their messages, records outcomes.

It follows the same rules as the alert sender: a message is saved as SUBMITTING before Meta is
called, and one whose outcome is unknown is never sent again. It runs as its own process and
stands aside whenever a glucose alert is waiting to be sent.
"""
import logging
import random
import time
import uuid
from collections.abc import Callable
from datetime import datetime, timedelta

from sqlalchemy import exists, select, update
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.domain import CampaignStatus, SkipReason, Status
from app.integrations.whatsapp_client import SendOutcome, WhatsAppClient
from app.models import Campaign, CampaignRecipient, Notification
from app.services.audit import transition, utcnow
from app.services.campaign_service import UNFINISHED, CampaignService, country_code
from app.services.campaign_templates import TemplatesUnavailable
from app.services.phone import last4
from app.services.status_service import MARKETING_STOPPED_CODE, record_marketing_opt_out

log = logging.getLogger(__name__)

# Errors that would hit every recipient: the campaign is paused instead of using up the whole list.
# 131031 account locked, 131042 payment problem, 131048 spam limit, 131063 marketing not allowed on
# this API, 132xxx template missing, wrong, paused or disabled, 368 blocked for policy violations.
PAUSE_ERROR_CODES = frozenset({368, 131031, 131042, 131048, 131063, 132000, 132001, 132005, 132007,
                               132012, 132015, 132016, 132068})


class CampaignSender:
    def __init__(self, sessions: sessionmaker[Session], campaigns: CampaignService,
                 client: WhatsAppClient | None, settings: Settings,
                 clock: Callable[[], datetime] = utcnow, sleep: Callable[[float], None] = time.sleep,
                 rng: random.Random | None = None):
        if settings.job_lease_seconds <= 2 * settings.whatsapp_http_timeout_seconds:
            raise ValueError("JOB_LEASE_SECONDS must be more than twice WHATSAPP_HTTP_TIMEOUT_SECONDS")
        if settings.whatsapp_sending_enabled:
            missing = settings.missing_campaign_sending_settings()
            if missing or client is None:
                raise ValueError(f"Sending is enabled but these settings are missing: {', '.join(missing)}")
        self._sessions = sessions
        self._campaigns = campaigns
        self._client = client
        self._s = settings
        self._now = clock
        self._sleep = sleep
        self._rng = rng or random.Random()
        self._paused_until: datetime | None = None
        self._next_send = 0.0

    # --- worker loop step ------------------------------------------------------
    def run_once(self) -> int:
        self.recover_stale()
        with self._sessions.begin() as s:
            self._campaigns.skip_cancelled(s)
        self.complete_finished()
        self.start_due()
        claimed = self.claim()
        for job_id in claimed:
            try:
                self.process(job_id)
            except Exception:
                # The job keeps its lease and is recovered after it expires.
                log.exception("Unexpected error processing campaign message %s", job_id)
        return len(claimed)

    def recover_stale(self) -> None:
        now = self._now()
        with self._sessions.begin() as s:
            for job in s.scalars(select(CampaignRecipient).where(
                    CampaignRecipient.status.in_([Status.IN_PROGRESS, Status.SUBMITTING]),
                    CampaignRecipient.lease_expires_at < now).with_for_update(skip_locked=True)).all():
                job.lease_expires_at = None
                if job.status == Status.IN_PROGRESS:
                    transition(s, job, Status.PENDING, now, "worker lease expired before sending")
                else:
                    transition(s, job, Status.UNKNOWN, now, "worker stopped after submitting; outcome unknown")

    def start_due(self) -> None:
        now = self._now()
        with self._sessions.begin() as s:
            for c in s.scalars(select(Campaign).where(
                    Campaign.status == CampaignStatus.SCHEDULED, Campaign.scheduled_at <= now)
                    .with_for_update(skip_locked=True)).all():
                self._campaigns.launch(s, c)
                log.info("Scheduled campaign %s started", c.id)

    def complete_finished(self) -> None:
        with self._sessions.begin() as s:
            r = CampaignRecipient
            for c in s.scalars(select(Campaign).where(
                    Campaign.status == CampaignStatus.RUNNING,
                    ~exists().where(r.campaign_id == Campaign.id, r.status.in_(UNFINISHED)))
                    .with_for_update(skip_locked=True)).all():
                c.status, c.updated_at = CampaignStatus.COMPLETED, self._now()
                log.info("Campaign %s completed", c.id)

    def alert_waiting(self, s: Session, now: datetime) -> bool:
        return s.scalar(select(exists().where(Notification.status == Status.PENDING,
                                              Notification.next_attempt_at <= now, Notification.expires_at > now)))

    def claim(self) -> list[uuid.UUID]:
        now = self._now()
        if self._paused_until and now < self._paused_until:
            return []
        with self._sessions.begin() as s:
            if self.alert_waiting(s, now):
                return []
            jobs = s.scalars(
                select(CampaignRecipient).join(Campaign, Campaign.id == CampaignRecipient.campaign_id)
                .where(Campaign.status == CampaignStatus.RUNNING, CampaignRecipient.status == Status.PENDING,
                       CampaignRecipient.next_attempt_at <= now)
                .order_by(CampaignRecipient.next_attempt_at, CampaignRecipient.user_id)
                .limit(self._s.worker_batch_size)
                .with_for_update(of=CampaignRecipient, skip_locked=True)).all()
            for job in jobs:
                job.lease_expires_at = now + timedelta(seconds=self._s.job_lease_seconds)
                transition(s, job, Status.IN_PROGRESS, now)
            return [job.id for job in jobs]

    # --- one message -----------------------------------------------------------
    def process(self, job_id: uuid.UUID) -> None:
        now = self._now()
        with self._sessions.begin() as s:
            job = s.get(CampaignRecipient, job_id, with_for_update=True)  # recovery skips locked jobs
            if job.status != Status.IN_PROGRESS:
                return
            c = s.get(Campaign, job.campaign_id)
            job.lease_expires_at = None
            if c.status != CampaignStatus.RUNNING:   # paused or cancelled since it was claimed
                transition(s, job, Status.PENDING, now, f"campaign is {c.status}")
                return
            if (self._paused_until and now < self._paused_until) or self.alert_waiting(s, now):
                transition(s, job, Status.PENDING, now, "waiting: alerts first, or sending paused")
                return
            if now >= job.expires_at:
                transition(s, job, Status.EXPIRED, now, "too late to send")
                return
            try:
                template = self._campaigns.templates.get(c.template_name, c.template_language)
            except TemplatesUnavailable as exc:
                job.next_attempt_at = now + timedelta(minutes=1)
                transition(s, job, Status.PENDING, now, str(exc))
                return
            if template is None:
                transition(s, job, Status.PENDING, now, "template is no longer approved")
                self._pause_campaign(s, c.id, "its template is not an approved campaign template", now)
                return
            check = self._campaigns.eligibility.check(s, job.user_id)
            reason = check.skip_reason
            if reason is None and self._campaigns.recently_offered(s, [job.user_id], c.id):
                reason = SkipReason.RECENT_OFFER
            if reason:
                job.skip_reason = reason
                transition(s, job, Status.SKIPPED, now, f"re-check before sending: {reason}")
                return
            to_digits = check.phone_digits
            job.phone_last4, job.country_code = last4(to_digits), country_code(to_digits)
            job.consent_reference = check.consent_reference
            components = template.components(c.coupon_code, c.template_parameters or {}, c.header_media_url)
            sender_id = c.sender_phone_number_id or self._s.campaign_sender_id

            if not self._s.whatsapp_sending_enabled:
                transition(s, job, Status.DRY_RUN, now,
                           f"sending disabled; would send {template.name} ({template.language})")
                return
            job.attempt_count += 1
            job.submitted_at = now
            job.lease_expires_at = now + timedelta(seconds=self._s.job_lease_seconds)
            transition(s, job, Status.SUBMITTING, now, f"attempt {job.attempt_count}")

        self._throttle()
        outcome = self._client.send_template(to_digits, template.name, template.language, components,
                                             str(job_id), sender_id)
        self._record(job_id, outcome, to_digits)

    def _record(self, job_id: uuid.UUID, outcome: SendOutcome, to_digits: str) -> None:
        now = self._now()
        with self._sessions.begin() as s:
            job = s.get(CampaignRecipient, job_id, with_for_update=True)
            job.lease_expires_at = None
            if outcome.kind == "accepted":
                job.wamid = job.wamid or outcome.wamid
                job.accepted_at = job.accepted_at or now
                job.meta_message_status = (outcome.message_status or "")[:40] or None
            if outcome.kind == "auth":
                self._paused_until = now + timedelta(seconds=self._s.auth_failure_pause_seconds)
            if outcome.error_code == MARKETING_STOPPED_CODE:
                record_marketing_opt_out(s, to_digits, "META_ERROR", now, self._s.phone_hash_key)
            if job.status not in (Status.SUBMITTING, Status.UNKNOWN):
                return   # a Meta webhook already reported the outcome, and that evidence wins
            job.last_error_code, job.last_error_detail = outcome.error_code, outcome.detail
            if outcome.kind == "accepted":
                transition(s, job, Status.ACCEPTED, now)
            elif outcome.kind == "unknown":
                transition(s, job, Status.UNKNOWN, now, outcome.detail)
            elif outcome.kind == "permanent":
                job.failed_at = now
                transition(s, job, Status.FAILED, now, outcome.detail)
                if outcome.error_code in PAUSE_ERROR_CODES:
                    self._pause_campaign(s, job.campaign_id, f"Meta error {outcome.detail}", now)
            else:  # retryable or auth
                self._schedule_retry(s, job, outcome, now)

    def _pause_campaign(self, s: Session, campaign_id: uuid.UUID, why: str, now: datetime) -> None:
        s.execute(update(Campaign).where(Campaign.id == campaign_id, Campaign.status == CampaignStatus.RUNNING)
                  .values(status=CampaignStatus.PAUSED, updated_at=now))
        log.error("Campaign %s paused: %s", campaign_id, why)

    def _schedule_retry(self, s: Session, job: CampaignRecipient, outcome: SendOutcome, now: datetime) -> None:
        if job.attempt_count >= self._s.max_send_attempts:
            job.failed_at = now
            transition(s, job, Status.FAILED, now, f"retries exhausted; last error {outcome.detail}")
            return
        ceiling = min(self._s.retry_max_seconds, self._s.retry_base_seconds * 2 ** (job.attempt_count - 1))
        delay = ceiling / 2 + self._rng.uniform(0, ceiling / 2)
        if outcome.kind == "auth":
            delay = max(delay, self._s.auth_failure_pause_seconds)
        job.next_attempt_at = now + timedelta(seconds=delay)
        transition(s, job, Status.PENDING, now, f"retry in {delay:.0f}s; {outcome.detail}")

    def _throttle(self) -> None:
        interval = 1.0 / self._s.campaign_max_sends_per_second
        wait = self._next_send - time.monotonic()
        if wait > 0:
            self._sleep(wait)
        self._next_send = max(time.monotonic(), self._next_send) + interval