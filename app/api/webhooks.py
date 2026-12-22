"""Meta webhook endpoints: subscription check (GET) and events (POST)."""
import hashlib
import hmac
import json
import logging

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import PlainTextResponse

from app.config import Settings, get_settings
from app.services.status_service import StatusService
from app.wiring import status_service

log = logging.getLogger(__name__)
router = APIRouter()


@router.get("/webhooks/whatsapp", response_class=PlainTextResponse)
def verify_subscription(request: Request, settings: Settings = Depends(get_settings)) -> str:
    if not settings.whatsapp_webhook_verify_token:
        raise HTTPException(503, "webhook verify token not configured")
    params = request.query_params
    token_ok = hmac.compare_digest(params.get("hub.verify_token", ""), settings.whatsapp_webhook_verify_token)
    if params.get("hub.mode") != "subscribe" or not token_ok:
        raise HTTPException(403, "verification failed")
    return params.get("hub.challenge", "")


@router.post("/webhooks/whatsapp")
async def receive_event(request: Request, settings: Settings = Depends(get_settings),
                        service: StatusService = Depends(status_service)) -> dict:
    if not settings.meta_app_secret:
        raise HTTPException(503, "app secret not configured")
    raw = await request.body()  # the signature covers the exact bytes Meta sent
    expected = "sha256=" + hmac.new(settings.meta_app_secret.encode(), raw, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, request.headers.get("X-Hub-Signature-256", "")):
        log.warning("Rejected webhook with an invalid signature")
        raise HTTPException(401, "invalid signature")
    try:
        payload = json.loads(raw)
    except ValueError:
        raise HTTPException(400, "invalid JSON")
    counts = await run_in_threadpool(service.handle, payload)  # an error here returns 500, so Meta retries
    log.info("Webhook processed: %s", dict(counts))
    return {"ok": True}
