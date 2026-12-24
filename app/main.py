"""FastAPI application: alert intake from the Glixify backend, campaigns, Meta webhooks, health and operations.

The workers run as separate processes:
    python -m app.workers.notification_worker
    python -m app.workers.campaign_worker
"""
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.api import alerts, campaigns, ops, webhooks
from app.config import get_settings

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    settings, log = get_settings(), logging.getLogger(__name__)
    if missing := settings.missing_intake_settings():
        log.warning("Alert intake is not ready; missing: %s", ", ".join(missing))
    if missing := settings.missing_webhook_settings():
        log.warning("Webhooks are not ready; missing: %s", ", ".join(missing))
    try:
        if not settings.operators():
            log.warning("Campaign API is disabled; set CAMPAIGN_OPERATORS to use it")
    except ValueError as exc:  # never stops the alert intake
        log.error("Campaign API is disabled: %s", exc)
    yield


app = FastAPI(title="Glixify WhatsApp Alert Notification Service", lifespan=lifespan)
app.include_router(alerts.router)
app.include_router(webhooks.router)
app.include_router(ops.router)
app.include_router(campaigns.router)