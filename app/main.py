"""FastAPI application: alert intake from the Glixify backend, Meta webhooks, health and operations.

The notification worker runs as a separate process:
    python -m app.workers.notification_worker
"""
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.api import alerts, ops, webhooks
from app.config import get_settings

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    settings, log = get_settings(), logging.getLogger(__name__)
    if missing := settings.missing_intake_settings():
        log.warning("Alert intake is not ready; missing: %s", ", ".join(missing))
    if missing := settings.missing_webhook_settings():
        log.warning("Webhooks are not ready; missing: %s", ", ".join(missing))
    yield


app = FastAPI(title="Glixify WhatsApp Alert Notification Service", lifespan=lifespan)
app.include_router(alerts.router)
app.include_router(webhooks.router)
app.include_router(ops.router)
