"""Campaign API. Every call needs a personal key: "Authorization: Bearer <key>"."""
import hmac
import logging
import uuid
from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator
from sqlalchemy.exc import SQLAlchemyError

from app.config import CampaignOperator, Settings, get_settings
from app.domain import Status
from app.integrations.user_directory import UserFilter
from app.services.campaign_service import CampaignDraft, CampaignError, CampaignService
from app.wiring import campaign_service

log = logging.getLogger(__name__)
router = APIRouter()


def operator(authorization: str = Header(default=""), settings: Settings = Depends(get_settings)) -> CampaignOperator:
    try:
        operators = settings.operators()
    except ValueError as exc:
        log.error("Campaign API is disabled: %s", exc)
        operators = []
    if not operators:
        raise HTTPException(503, "the campaign API is not configured")
    found = None
    for candidate in operators:  # every key is compared, so timing reveals nothing
        if hmac.compare_digest(authorization.encode(), f"Bearer {candidate.key}".encode()):
            found = candidate
    if found is None:
        raise HTTPException(401, "invalid or missing key")
    return found


def service(_: CampaignOperator = Depends(operator)) -> CampaignService:
    try:
        return campaign_service()
    except ValueError as exc:   # settings or templates file not ready
        log.error("Campaign API is not ready: %s", exc)
        raise HTTPException(503, f"campaigns are not ready: {exc}")


Operator = Annotated[CampaignOperator, Depends(operator)]
Service = Annotated[CampaignService, Depends(service)]
Limit = Annotated[int, Query(ge=1, le=200)]
Offset = Annotated[int, Query(ge=0)]


def _run(action, *args) -> dict:
    try:
        return action(*args)
    except CampaignError as exc:
        raise HTTPException(exc.status_code, str(exc))
    except SQLAlchemyError:
        log.exception("Campaign request failed")
        raise HTTPException(503, "a database is temporarily unavailable; nothing was changed")


class FilterIn(BaseModel):
    model_config = ConfigDict(extra="forbid")   # an unknown filter must never silently mean "everyone"
    search: str = Field(default="", max_length=100)
    city: str = Field(default="", max_length=100)
    state: str = Field(default="", max_length=100)
    with_consent: bool = False
    registered_from: date | None = None
    registered_to: date | None = None

    def to_filter(self) -> UserFilter:
        return UserFilter(**self.model_dump())


class CampaignIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=100)
    template_name: str = Field(min_length=1, max_length=100)
    template_language: str = Field(min_length=1, max_length=15)
    coupon_code: str | None = Field(default=None, max_length=50)
    template_parameters: dict[str, str] = Field(default_factory=dict)
    header_media_url: str | None = Field(default=None, max_length=500)
    user_ids: list[Annotated[int, Field(gt=0, lt=2**31)]] | None = None
    user_filter: FilterIn | None = None

    @model_validator(mode="after")
    def _one_audience(self):
        if (self.user_ids is None) == (self.user_filter is None):
            raise ValueError("give either user_ids or user_filter")
        return self

    def to_draft(self) -> CampaignDraft:
        return CampaignDraft(self.name, self.template_name, self.template_language, self.coupon_code or None,
                             self.template_parameters, self.header_media_url or None, self.user_ids,
                             self.user_filter.to_filter() if self.user_filter else None)


class ApproveIn(BaseModel):
    updated_at: AwareDatetime    # of the version the approver reviewed


class ScheduleIn(BaseModel):
    scheduled_at: AwareDatetime


class TestIn(BaseModel):
    __test__ = False             # not a pytest class
    phone: str = Field(max_length=20)


@router.get("/api/v1/campaign-options")
def options(who: Operator, campaigns: Service, settings: Settings = Depends(get_settings)) -> dict:
    return {"user_id": who.user_id, "role": who.role, "sending_enabled": settings.whatsapp_sending_enabled,
            "restricted_to_test_recipients": settings.whatsapp_restrict_to_test_recipients,
            "consent_configured": bool(settings.marketing_consent_type),
            "max_recipients": settings.campaign_max_recipients,
            "templates": [{"name": t.name, "language": t.language, "body_text": t.body_text,
                           "parameters": t.typed_parameters, "needs_coupon": t.needs_coupon, "header": t.header}
                          for t in campaigns.templates.all()]}


@router.get("/api/v1/campaign-users")
def users(campaigns: Service, filters: Annotated[FilterIn, Depends()], limit: Limit = 50, offset: Offset = 0) -> dict:
    return _run(campaigns.list_users, filters.to_filter(), limit, offset)


@router.get("/api/v1/campaigns")
def list_campaigns(campaigns: Service, limit: Limit = 50, offset: Offset = 0) -> dict:
    return _run(campaigns.list_campaigns, limit, offset)


@router.post("/api/v1/campaigns", status_code=201)
def create(body: CampaignIn, who: Operator, campaigns: Service) -> dict:
    return _run(campaigns.create, body.to_draft(), who)


@router.get("/api/v1/campaigns/{campaign_id}")
def get(campaign_id: uuid.UUID, campaigns: Service) -> dict:
    return _run(campaigns.get, campaign_id)


@router.put("/api/v1/campaigns/{campaign_id}")
def edit(campaign_id: uuid.UUID, body: CampaignIn, who: Operator, campaigns: Service) -> dict:
    return _run(campaigns.edit, campaign_id, body.to_draft(), who)


@router.get("/api/v1/campaigns/{campaign_id}/preview")
def preview(campaign_id: uuid.UUID, campaigns: Service) -> dict:
    return _run(campaigns.preview, campaign_id)


@router.post("/api/v1/campaigns/{campaign_id}/test")
def test_send(campaign_id: uuid.UUID, body: TestIn, who: Operator, campaigns: Service) -> dict:
    return _run(campaigns.test_send, campaign_id, body.phone, who)


@router.post("/api/v1/campaigns/{campaign_id}/approve")
def approve(campaign_id: uuid.UUID, body: ApproveIn, who: Operator, campaigns: Service) -> dict:
    return _run(campaigns.approve, campaign_id, body.updated_at, who)


@router.post("/api/v1/campaigns/{campaign_id}/schedule")
def schedule(campaign_id: uuid.UUID, body: ScheduleIn, who: Operator, campaigns: Service) -> dict:
    return _run(campaigns.schedule, campaign_id, body.scheduled_at, who)


@router.post("/api/v1/campaigns/{campaign_id}/start")
def start(campaign_id: uuid.UUID, who: Operator, campaigns: Service) -> dict:
    return _run(campaigns.start, campaign_id, who)


@router.post("/api/v1/campaigns/{campaign_id}/pause")
def pause(campaign_id: uuid.UUID, who: Operator, campaigns: Service) -> dict:
    return _run(campaigns.pause, campaign_id, who)


@router.post("/api/v1/campaigns/{campaign_id}/resume")
def resume(campaign_id: uuid.UUID, who: Operator, campaigns: Service) -> dict:
    return _run(campaigns.resume, campaign_id, who)


@router.post("/api/v1/campaigns/{campaign_id}/cancel")
def cancel(campaign_id: uuid.UUID, who: Operator, campaigns: Service) -> dict:
    return _run(campaigns.cancel, campaign_id, who)


@router.get("/api/v1/campaigns/{campaign_id}/report")
def report(campaign_id: uuid.UUID, campaigns: Service) -> dict:
    return _run(campaigns.report, campaign_id)


@router.get("/api/v1/campaigns/{campaign_id}/recipients")
def recipients(campaign_id: uuid.UUID, campaigns: Service, status: Status | None = None,
               limit: Limit = 50, offset: Offset = 0) -> dict:
    return _run(campaigns.recipients, campaign_id, status, limit, offset)