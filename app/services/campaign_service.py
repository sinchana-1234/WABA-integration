"""Campaign life cycle: draft, approve, schedule or start, pause, resume, cancel, report.

    DRAFT --approve--> DRAFT (approved) --schedule--> SCHEDULED --(worker, when due)--> RUNNING
                                        --start-----> RUNNING <--resume-- / --pause--> PAUSED
    RUNNING --(worker, when every message is settled)--> COMPLETED;  anything unfinished --cancel--> CANCELLED

A draft stores the exact user IDs chosen, so what was approved is what is sent. Any edit
removes the approval, and nobody can approve a campaign they created.
"""
import logging
import uuid
from collections import Counter
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta

from sqlalchemy import func, or_, select, update
from sqlalchemy.orm import Session, sessionmaker

from app.config import CampaignOperator, Settings
from app.domain import CampaignStatus, SkipReason, Status
from app.integrations.user_directory import UserDirectory, UserFilter
from app.integrations.whatsapp_client import WhatsAppClient
from app.models import Campaign, CampaignRecipient
from app.services.audit import transition, utcnow
from app.services.campaign_templates import (CampaignContentError, CampaignTemplate, CampaignTemplates,
                                             TemplatesUnavailable)
from app.services.marketing_eligibility import MarketingEligibility
from app.services.phone import last4, to_whatsapp_digits

log = logging.getLogger(__name__)

UNFINISHED = (Status.PENDING, Status.IN_PROGRESS, Status.SUBMITTING)


class CampaignError(Exception):
    def __init__(self, status_code: int, message: str):
        super().__init__(message)
        self.status_code = status_code


@dataclass(frozen=True)
class CampaignDraft:
    name: str
    template_name: str
    template_language: str
    coupon_code: str | None
    template_parameters: dict[str, str]
    header_media_url: str | None
    user_ids: list[int] | None        # chosen one by one, or ...
    user_filter: UserFilter | None    # ... everyone matching a filter


def country_code(digits: str) -> str | None:
    """Only India is recognised; other countries are left empty rather than guessed."""
    return "91" if len(digits) == 12 and digits.startswith("91") else None


class CampaignService:
    def __init__(self, sessions: sessionmaker[Session], users: UserDirectory, eligibility: MarketingEligibility,
                 templates: CampaignTemplates, client: WhatsAppClient | None, settings: Settings,
                 clock: Callable[[], datetime] = utcnow):
        self._sessions = sessions
        self.users = users
        self.eligibility = eligibility
        self.templates = templates
        self._client = client
        self._s = settings
        self._now = clock

    # --- users ---------------------------------------------------------------
    def list_users(self, f: UserFilter, limit: int, offset: int) -> dict:
        listed = self.users.page(f, limit, offset)
        with self._sessions() as s:
            checks = self.eligibility.check_many(s, [u.user_id for u in listed])
        return {"total": self.users.count(f), "users": [
            {**asdict(u), "phone_last4": last4(checks[u.user_id].phone_digits) if checks[u.user_id].phone_digits else None,
             "can_receive": checks[u.user_id].ok, "reason": checks[u.user_id].skip_reason} for u in listed]}

    def template_options(self) -> dict:
        """Templates the admin can choose from, and the Marketing templates that cannot be used, with the reason."""
        try:
            return {"templates_source": self.templates.source,
                    "templates": [{"name": t.name, "language": t.language, "body_text": t.body_text,
                                   "parameters": t.typed_parameters, "needs_coupon": t.needs_coupon,
                                   "header": t.header} for t in self.templates.all()],
                    "unusable_templates": self.templates.unusable()}
        except TemplatesUnavailable as exc:
            raise CampaignError(503, str(exc))

    # --- drafts --------------------------------------------------------------
    def _template(self, name: str, language: str) -> CampaignTemplate:
        try:
            template = self.templates.get(name, language)
        except TemplatesUnavailable as exc:
            raise CampaignError(503, str(exc))
        if template is None:
            raise CampaignError(422, f"template {name} ({language}) is not an approved campaign template")
        return template

    def _audience(self, draft: CampaignDraft) -> dict:
        limit = self._s.campaign_max_recipients
        if draft.user_filter is not None:
            ids = self.users.matching_ids(draft.user_filter, limit + 1)
            chosen = {k: str(v) if hasattr(v, "isoformat") else v for k, v in asdict(draft.user_filter).items() if v}
        else:
            ids, chosen = sorted(set(draft.user_ids or [])), None
        if not ids:
            raise CampaignError(422, "no users are selected")
        if len(ids) > limit:
            raise CampaignError(422, f"more than {limit} users are selected (CAMPAIGN_MAX_RECIPIENTS)")
        return {"filter": chosen, "user_ids": ids}

    def _fill(self, c: Campaign, draft: CampaignDraft) -> None:
        template = self._template(draft.template_name, draft.template_language)
        try:
            template.validate(draft.coupon_code, draft.template_parameters, draft.header_media_url)
        except CampaignContentError as exc:
            raise CampaignError(422, str(exc))
        c.name = draft.name
        c.template_name, c.template_language = template.name, template.language
        c.coupon_code, c.header_media_url = draft.coupon_code, draft.header_media_url
        c.template_parameters = draft.template_parameters
        c.audience_filter = self._audience(draft)
        c.sender_phone_number_id = self._s.campaign_sender_id
        c.updated_at = self._now()

    def create(self, draft: CampaignDraft, by: CampaignOperator) -> dict:
        now = self._now()
        c = Campaign(id=uuid.uuid4(), status=CampaignStatus.DRAFT, created_by=by.user_id, created_at=now)
        self._fill(c, draft)
        with self._sessions.begin() as s:
            s.add(c)
        log.info("Campaign %s created by %s", c.id, by.user_id)
        return self.view(c, details=True)

    def edit(self, campaign_id: uuid.UUID, draft: CampaignDraft, by: CampaignOperator) -> dict:
        with self._sessions.begin() as s:
            c = self._locked(s, campaign_id, CampaignStatus.DRAFT)
            self._fill(c, draft)
            # Whoever edits becomes the author, so an approver cannot change and then approve it alone.
            c.created_by = by.user_id
            c.approved_by = c.approved_at = None
        log.info("Campaign %s edited by %s", campaign_id, by.user_id)
        return self.view(c, details=True)

    # --- reading -------------------------------------------------------------
    @staticmethod
    def _locked(s: Session, campaign_id: uuid.UUID, *allowed: CampaignStatus) -> Campaign:
        c = s.get(Campaign, campaign_id, with_for_update=True)
        if c is None:
            raise CampaignError(404, "campaign not found")
        if c.status not in allowed:
            raise CampaignError(409, f"not possible while the campaign is {c.status}")
        return c

    def _get(self, s: Session, campaign_id: uuid.UUID) -> Campaign:
        c = s.get(Campaign, campaign_id)
        if c is None:
            raise CampaignError(404, "campaign not found")
        return c

    @staticmethod
    def view(c: Campaign, details: bool = False) -> dict:
        result = {name: getattr(c, name) for name in (
            "id", "name", "template_name", "template_language", "coupon_code", "template_parameters",
            "header_media_url", "status", "scheduled_at", "created_by", "approved_by", "approved_at",
            "created_at", "updated_at")}
        result["audience_count"] = len(c.audience_filter.get("user_ids", []))
        if details:
            result["user_ids"] = c.audience_filter.get("user_ids", [])
            result["user_filter"] = c.audience_filter.get("filter")
        return result

    def list_campaigns(self, limit: int, offset: int) -> dict:
        with self._sessions() as s:
            rows = s.scalars(select(Campaign).order_by(Campaign.created_at.desc(), Campaign.id)
                             .limit(limit).offset(offset)).all()
            return {"total": s.scalar(select(func.count()).select_from(Campaign)),
                    "campaigns": [self.view(c) for c in rows]}

    def get(self, campaign_id: uuid.UUID) -> dict:
        with self._sessions() as s:
            return self.view(self._get(s, campaign_id), details=True)

    def preview(self, campaign_id: uuid.UUID) -> dict:
        """The message as it will read, and who would receive it if it started now."""
        with self._sessions() as s:
            c = self._get(s, campaign_id)
            template = self._template(c.template_name, c.template_language)
            reasons = self._reasons(s, c)[1]
        skipped = Counter(str(r) for r in reasons.values() if r)
        return {"message": template.preview(c.coupon_code, c.template_parameters or {}),
                "selected": len(reasons), "would_send": len(reasons) - skipped.total(), "skipped": dict(skipped),
                "sending_enabled": self._s.whatsapp_sending_enabled}

    def _reasons(self, s: Session, c: Campaign):
        """The check result and final skip reason (or None) of every selected user."""
        ids = c.audience_filter["user_ids"]
        checks = self.eligibility.check_many(s, ids)
        recent = self.recently_offered(s, ids, c.id)
        return checks, {uid: checks[uid].skip_reason or (SkipReason.RECENT_OFFER if uid in recent else None)
                        for uid in ids}

    def recently_offered(self, s: Session, user_ids: list[int], campaign_id: uuid.UUID) -> set[int]:
        days = self._s.campaign_min_days_between_offers
        if days <= 0:
            return set()
        since = self._now() - timedelta(days=days)
        r = CampaignRecipient
        return set(s.scalars(select(r.user_id).where(
            r.user_id.in_(user_ids), r.campaign_id != campaign_id, r.status != Status.FAILED,
            or_(r.sent_at >= since, r.submitted_at >= since))))

    def report(self, campaign_id: uuid.UUID) -> dict:
        r = CampaignRecipient
        with self._sessions() as s:
            c = self._get(s, campaign_id)

            def grouped(column, *where) -> dict:
                return {str(k): n for k, n in s.execute(
                    select(column, func.count()).where(r.campaign_id == campaign_id, *where).group_by(column))}

            def reached(*columns) -> int:
                return s.scalar(select(func.count()).where(
                    r.campaign_id == campaign_id, or_(*(col.is_not(None) for col in columns))))

            return {"campaign": self.view(c), "by_status": grouped(r.status),
                    "accepted": reached(r.accepted_at, r.sent_at, r.delivered_at, r.read_at),
                    "sent": reached(r.sent_at, r.delivered_at, r.read_at),
                    "delivered": reached(r.delivered_at, r.read_at), "read": reached(r.read_at),
                    "skipped_by_reason": grouped(r.skip_reason, r.skip_reason.is_not(None)),
                    "failed_by_error_code": grouped(r.last_error_code, r.status == Status.FAILED),
                    "billable": s.scalar(select(func.count()).where(r.campaign_id == campaign_id, r.billable))}

    def recipients(self, campaign_id: uuid.UUID, status: str | None, limit: int, offset: int) -> dict:
        where = [CampaignRecipient.campaign_id == campaign_id]
        if status:
            where.append(CampaignRecipient.status == status)
        with self._sessions() as s:
            self._get(s, campaign_id)
            rows = s.scalars(select(CampaignRecipient).where(*where).order_by(CampaignRecipient.user_id)
                             .limit(limit).offset(offset)).all()
            total = s.scalar(select(func.count()).select_from(CampaignRecipient).where(*where))
        return {"total": total, "recipients": [{name: getattr(row, name) for name in (
            "user_id", "phone_last4", "status", "skip_reason", "attempt_count", "last_error_code",
            "last_error_detail", "sent_at", "delivered_at", "read_at", "failed_at")} for row in rows]}

    # --- actions -------------------------------------------------------------
    def approve(self, campaign_id: uuid.UUID, seen_updated_at: datetime, by: CampaignOperator) -> dict:
        if by.role != "APPROVER":
            raise CampaignError(403, "your key cannot approve campaigns")
        with self._sessions.begin() as s:
            c = self._locked(s, campaign_id, CampaignStatus.DRAFT)
            if c.created_by == by.user_id:
                raise CampaignError(403, "a campaign must be approved by a different person than its author")
            if c.updated_at != seen_updated_at:
                raise CampaignError(409, "the campaign was changed after you opened it; review it again")
            c.approved_by, c.approved_at, c.updated_at = by.user_id, self._now(), self._now()
        log.info("Campaign %s approved by %s", campaign_id, by.user_id)
        return self.view(c)

    def _ready(self, c: Campaign) -> None:
        if c.approved_by is None:
            raise CampaignError(409, "the campaign is not approved yet")
        if self._s.whatsapp_sending_enabled and (missing := self._s.missing_campaign_sending_settings()):
            raise CampaignError(503, f"sending is enabled but these settings are missing: {', '.join(missing)}")
        self._template(c.template_name, c.template_language)

    def schedule(self, campaign_id: uuid.UUID, at: datetime, by: CampaignOperator) -> dict:
        if at <= self._now():
            raise CampaignError(422, "the start time must be in the future")
        with self._sessions.begin() as s:
            c = self._locked(s, campaign_id, CampaignStatus.DRAFT)
            self._ready(c)
            c.status, c.scheduled_at, c.updated_at = CampaignStatus.SCHEDULED, at, self._now()
        log.info("Campaign %s scheduled for %s by %s", campaign_id, at, by.user_id)
        return self.view(c)

    def start(self, campaign_id: uuid.UUID, by: CampaignOperator) -> dict:
        with self._sessions.begin() as s:
            c = self._locked(s, campaign_id, CampaignStatus.DRAFT, CampaignStatus.SCHEDULED)
            self._ready(c)
            self.launch(s, c)
        log.info("Campaign %s started by %s", campaign_id, by.user_id)
        return self.view(c)

    def launch(self, s: Session, c: Campaign) -> None:
        """Creates one job per selected user (skipped ones with their reason) and marks the campaign
        running, in the caller's transaction. The campaign row must be locked."""
        now = self._now()
        expires_at = now + timedelta(hours=self._s.campaign_expiry_hours)
        checks, reasons = self._reasons(s, c)
        for user_id, reason in reasons.items():
            digits = checks[user_id].phone_digits
            job = CampaignRecipient(
                id=uuid.uuid4(), campaign_id=c.id, user_id=user_id, skip_reason=reason,
                phone_last4=last4(digits) if digits else None, country_code=country_code(digits) if digits else None,
                consent_reference=checks[user_id].consent_reference, attempt_count=0,
                next_attempt_at=now, expires_at=expires_at, created_at=now)
            s.add(job)
            transition(s, job, Status.SKIPPED if reason else Status.PENDING, now, reason)
        c.sender_phone_number_id = self._s.campaign_sender_id
        c.status, c.updated_at = CampaignStatus.RUNNING, now

    def pause(self, campaign_id: uuid.UUID, by: CampaignOperator) -> dict:
        with self._sessions.begin() as s:
            c = self._locked(s, campaign_id, CampaignStatus.RUNNING)
            c.status, c.updated_at = CampaignStatus.PAUSED, self._now()
        log.info("Campaign %s paused by %s", campaign_id, by.user_id)
        return self.view(c)

    def resume(self, campaign_id: uuid.UUID, by: CampaignOperator) -> dict:
        now = self._now()
        with self._sessions.begin() as s:
            c = self._locked(s, campaign_id, CampaignStatus.PAUSED)
            self._ready(c)
            # The time spent paused does not count towards expiry.
            s.execute(update(CampaignRecipient)
                      .where(CampaignRecipient.campaign_id == c.id, CampaignRecipient.status == Status.PENDING)
                      .values(expires_at=now + timedelta(hours=self._s.campaign_expiry_hours), updated_at=now))
            c.status, c.updated_at = CampaignStatus.RUNNING, now
        log.info("Campaign %s resumed by %s", campaign_id, by.user_id)
        return self.view(c)

    def cancel(self, campaign_id: uuid.UUID, by: CampaignOperator) -> dict:
        with self._sessions.begin() as s:
            c = self._locked(s, campaign_id, CampaignStatus.DRAFT, CampaignStatus.SCHEDULED,
                             CampaignStatus.RUNNING, CampaignStatus.PAUSED)
            c.status, c.updated_at = CampaignStatus.CANCELLED, self._now()
            s.flush()
            self.skip_cancelled(s)
        log.info("Campaign %s cancelled by %s", campaign_id, by.user_id)
        return self.view(c)

    def skip_cancelled(self, s: Session) -> None:
        """Messages of cancelled campaigns that were not sent yet become SKIPPED. The worker repeats
        this, for messages that were being worked on at the moment of the cancellation."""
        jobs = s.scalars(select(CampaignRecipient).join(Campaign, Campaign.id == CampaignRecipient.campaign_id)
                         .where(Campaign.status == CampaignStatus.CANCELLED, CampaignRecipient.status == Status.PENDING)
                         .with_for_update(of=CampaignRecipient, skip_locked=True)).all()
        for job in jobs:
            job.skip_reason = SkipReason.CAMPAIGN_CANCELLED
            transition(s, job, Status.SKIPPED, self._now(), SkipReason.CAMPAIGN_CANCELLED)

    def test_send(self, campaign_id: uuid.UUID, phone: str, by: CampaignOperator) -> dict:
        """Sends the draft to one approved test number (WHATSAPP_TEST_RECIPIENTS), never to anyone else."""
        digits = to_whatsapp_digits(phone)
        if digits is None or digits not in self._s.test_recipient_digits:
            raise CampaignError(422, "the number is not in WHATSAPP_TEST_RECIPIENTS")
        with self._sessions() as s:
            c = self._get(s, campaign_id)
            template = self._template(c.template_name, c.template_language)
        values = c.template_parameters or {}
        result = {"message": template.preview(c.coupon_code, values), "phone_last4": last4(digits)}
        if not self._s.whatsapp_sending_enabled:
            return {**result, "result": "DRY_RUN", "detail": "sending is disabled; nothing was sent"}
        if (missing := self._s.missing_campaign_sending_settings()) or self._client is None:
            raise CampaignError(503, f"these settings are missing: {', '.join(missing)}")
        outcome = self._client.send_template(
            digits, template.name, template.language,
            template.components(c.coupon_code, values, c.header_media_url),
            f"campaign-test-{uuid.uuid4()}", self._s.campaign_sender_id)
        log.info("Campaign %s test message by %s: %s", campaign_id, by.user_id, outcome.kind)
        return {**result, "result": outcome.kind.upper(), "detail": outcome.detail}