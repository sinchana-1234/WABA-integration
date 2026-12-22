"""FastAPI application: Meta webhooks, health and operations endpoints.

The two background workers run as separate processes:
    python -m app.workers.alert_fetcher
    python -m app.workers.notification_worker
"""
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.api import ops, webhooks
from app.config import get_settings

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    missing = get_settings().missing_webhook_settings()
    if missing:
        logging.getLogger(__name__).warning("Webhooks are not ready; missing: %s", ", ".join(missing))
    yield


app = FastAPI(title="Glixify WhatsApp Alert Notification Service", lifespan=lifespan)
app.include_router(webhooks.router)
app.include_router(ops.router)
