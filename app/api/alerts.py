"""Alert intake: the Glixify backend sends each glucose alert here, server to server.

Glixify has already detected and classified the alert; this endpoint only validates it and hands
it to the existing alert processor, which stores it and queues the WhatsApp jobs in one
transaction. The answer is sent only after that commit. WhatsApp sending happens later, in the
notification worker, so the caller never waits for Meta.
"""
import hmac
import logging
from datetime import timedelta

from fastapi import APIRouter, Depends, Header, HTTPException
from fastapi.responses import JSONResponse
from pydantic import AwareDatetime, BaseModel, Field, field_validator
from sqlalchemy.exc import SQLAlchemyError

from app.config import Settings, get_settings
from app.domain import IntakeOutcome
from app.integrations.alert_source import SourceAlert
from app.services.alert_processor import AlertProcessor
from app.wiring import alert_processor

log = logging.getLogger(__name__)
router = APIRouter()


class GlucoseAlertIn(BaseModel):
    """The fields agreed with the Glixify backend. Any other field is ignored and not stored."""
    alert_id: str = Field(min_length=1, max_length=64)
    patient_user_id: int = Field(gt=0)
    glucose_level: str = Field(pattern=r"^[A-Za-z0-9_]{1,32}$")   # Glixify's own classification
    glucose_value: float | None = Field(default=None, ge=0, allow_inf_nan=False)  # mg/dL
    alert_created_at: AwareDatetime                                 # must carry a time-zone offset
    # Proposed, pending confirmation by the Glixify backend team: the threshold that was crossed.
    alert_threshold: float | None = Field(default=None, ge=0, allow_inf_nan=False)  # mg/dL

    @field_validator("alert_id", mode="before")
    @classmethod
    def _id_as_text(cls, value):
        # Glixify IDs are numeric; accept 48213 as well as "48213".
        if isinstance(value, int) and not isinstance(value, bool):
            return str(value)
        return value


def require_alert_key(authorization: str = Header(default=""),
                      settings: Settings = Depends(get_settings)) -> None:
    if not settings.alert_api_key:
        raise HTTPException(503, "alert intake is not configured")
    if not hmac.compare_digest(authorization.encode(), f"Bearer {settings.alert_api_key}".encode()):
        raise HTTPException(401, "invalid or missing API key")


def intake_processor() -> AlertProcessor:
    try:
        return alert_processor()
    except ValueError as exc:  # approval-dependent settings not set yet
        log.error("Alert received but intake is not ready: %s", exc)
        raise HTTPException(503, "alert intake is not ready")


@router.post("/api/v1/glucose-alerts", dependencies=[Depends(require_alert_key)])
def receive_glucose_alert(body: GlucoseAlertIn, settings: Settings = Depends(get_settings),
                          processor: AlertProcessor = Depends(intake_processor)) -> JSONResponse:
    if body.alert_created_at > processor.now() + timedelta(seconds=settings.alert_clock_skew_seconds):
        raise HTTPException(422, [{"loc": ["body", "alert_created_at"], "type": "value_error",
                                   "msg": "alert_created_at is in the future"}])
    alert = SourceAlert(source_alert_id=body.alert_id, patient_id=body.patient_user_id,
                        glucose_level=body.glucose_level, glucose_value=body.glucose_value,
                        alert_created_at=body.alert_created_at, alert_threshold=body.alert_threshold)
    try:
        result = processor.process_alert(alert)
    except SQLAlchemyError:
        # Our PostgreSQL or Glixify MySQL failed; the transaction was rolled back. The caller
        # cannot know whether anything was stored, so it retries with the same alert ID.
        log.exception("Alert %s could not be processed", body.alert_id)
        raise HTTPException(503, "temporarily unavailable; retry with the same alert_id")

    if result.outcome is IntakeOutcome.ACCEPTED:
        return JSONResponse({"status": "accepted", "alert_id": body.alert_id}, status_code=202)
    if result.outcome is IntakeOutcome.DUPLICATE:
        return JSONResponse({"status": "duplicate", "alert_id": body.alert_id}, status_code=200)
    return JSONResponse({"status": "conflict", "alert_id": body.alert_id,
                         "conflicting_fields": list(result.conflicting_fields)}, status_code=409)
