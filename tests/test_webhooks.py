import hashlib
import hmac
import json
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.config import get_settings
from app.domain import Role, Status
from app.integrations.whatsapp_client import SendOutcome
from app.main import app
from app.models import Notification, OptOut, StatusEvent
from app.services.alert_processor import AlertProcessor
from app.services.notification_sender import NotificationSender
from app.services.recipient_service import RecipientService
from app.services.status_service import StatusService
from app.wiring import status_service
from tests.conftest import PATIENT, FakeSource, alert, make_settings
from tests.test_notification_sender import FakeClient


@pytest.fixture
def api(sessions, clock):
    settings = make_settings()
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[status_service] = lambda: StatusService(sessions, settings, clock)
    yield TestClient(app)
    app.dependency_overrides.clear()


@pytest.fixture
def sent_jobs(sessions, recipients, templates, clock):
    """Three jobs accepted by (mocked) Meta as wamid.1, wamid.2, wamid.3."""
    settings = make_settings(whatsapp_sending_enabled=True)
    processor = AlertProcessor(sessions, recipients, templates, settings, clock)
    source = FakeSource()
    processor.run_once(source)
    source.alerts.append(alert(1, clock))
    processor.run_once(source)
    NotificationSender(sessions, recipients, templates, FakeClient(), settings, clock, sleep=lambda _: None).run_once()
    with sessions() as s:
        return {n.wamid: n.id for n in s.scalars(select(Notification))}


def post(api, payload, secret="test-app-secret"):
    raw = json.dumps(payload).encode()
    signature = "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    return api.post("/webhooks/whatsapp", content=raw,
                    headers={"X-Hub-Signature-256": signature, "Content-Type": "application/json"})


def envelope(statuses=(), messages=(), waba="WABA", phone_id="PNID"):
    return {"object": "whatsapp_business_account", "entry": [{"id": waba, "changes": [{
        "field": "messages",
        "value": {"messaging_product": "whatsapp", "metadata": {"phone_number_id": phone_id},
                  "statuses": list(statuses), "messages": list(messages)}}]}]}


def status(wamid, value, ts=1766390000, callback=None, code=None):
    obj = {"id": wamid, "status": value, "timestamp": str(ts), "recipient_id": "919800000100"}
    if callback:
        obj["biz_opaque_callback_data"] = callback
    if code:
        obj["errors"] = [{"code": code, "title": "error"}]
    return obj


def job_status(sessions, job_id):
    with sessions() as s:
        return s.get(Notification, job_id).status


def test_subscription_verification(api):
    ok = api.get("/webhooks/whatsapp", params={"hub.mode": "subscribe", "hub.verify_token": "test-verify",
                                               "hub.challenge": "12345"})
    assert (ok.status_code, ok.text) == (200, "12345")
    bad = api.get("/webhooks/whatsapp", params={"hub.mode": "subscribe", "hub.verify_token": "wrong",
                                                "hub.challenge": "12345"})
    assert bad.status_code == 403


def test_invalid_signature_is_rejected_and_nothing_stored(api, sessions, sent_jobs):
    response = post(api, envelope([status("wamid.1", "delivered")]), secret="wrong-secret")
    assert response.status_code == 401
    with sessions() as s:
        assert s.scalar(select(func.count()).select_from(StatusEvent)) == 0


def test_statuses_move_forward_only_and_duplicates_are_ignored(api, sessions, sent_jobs):
    job = sent_jobs["wamid.1"]
    post(api, envelope([status("wamid.1", "read", ts=1766390030)]))
    post(api, envelope([status("wamid.1", "delivered", ts=1766390020)]))   # late, out of order
    post(api, envelope([status("wamid.1", "sent", ts=1766390010)]))
    post(api, envelope([status("wamid.1", "read", ts=1766390030)]))        # Meta retry
    with sessions() as s:
        n = s.get(Notification, job)
        assert n.status == Status.READ
        assert n.sent_at and n.delivered_at and n.read_at                   # timestamps still recorded
        assert s.scalar(select(func.count()).select_from(StatusEvent)) == 3


def test_failed_after_delivered_does_not_regress(api, sessions, sent_jobs):
    job = sent_jobs["wamid.2"]
    post(api, envelope([status("wamid.2", "delivered")]))
    post(api, envelope([status("wamid.2", "failed", code=131026)]))
    assert job_status(sessions, job) == Status.DELIVERED


def test_failed_before_delivery_marks_job_failed(api, sessions, sent_jobs):
    job = sent_jobs["wamid.3"]
    post(api, envelope([status("wamid.3", "failed", code=131026)]))
    with sessions() as s:
        n = s.get(Notification, job)
        assert (n.status, n.last_error_code) == (Status.FAILED, 131026)


def test_unknown_outcome_is_resolved_by_callback_data(api, sessions, recipients, templates, clock):
    settings = make_settings(whatsapp_sending_enabled=True)
    processor = AlertProcessor(sessions, recipients, templates, settings, clock)
    source = FakeSource()
    processor.run_once(source)
    source.alerts.append(alert(7, clock))
    processor.run_once(source)
    client = FakeClient(*[SendOutcome("unknown", detail="no response")] * 3)
    NotificationSender(sessions, recipients, templates, client, settings, clock, sleep=lambda _: None).run_once()
    job_id = client.calls[0][3]
    post(api, envelope([status("wamid.late", "sent", callback=job_id)]))
    with sessions() as s:
        n = s.get(Notification, uuid.UUID(job_id))
        assert (n.status, n.wamid) == (Status.SENT, "wamid.late")


def test_unmatched_and_foreign_events(api, sessions, sent_jobs):
    post(api, envelope([status("wamid.unknown", "delivered")]))
    post(api, envelope([status("wamid.1", "delivered")], phone_id="OTHER"))
    with sessions() as s:
        events = s.scalars(select(StatusEvent)).all()
        assert [(e.wamid, e.matched) for e in events] == [("wamid.unknown", False)]
        assert "recipient_id" not in events[0].payload                    # phone numbers not stored


def test_stop_reply_records_opt_out_and_blocks_future_sends(api, sessions, directory, templates, clock):
    inbound = {"from": "919800000100", "id": "wamid.in", "timestamp": "1766390000",
               "type": "text", "text": {"body": " stop "}}
    assert post(api, envelope(messages=[inbound])).status_code == 200
    with sessions() as s:
        assert s.scalar(select(func.count()).select_from(OptOut)) == 1
    with sessions() as s:
        check = RecipientService(directory, make_settings()).check(s, PATIENT, PATIENT, Role.PATIENT)
    assert check.skip_reason == "OPTED_OUT"


def test_ops_summary_requires_key(api, sessions, sent_jobs):
    from app.database import session_factory
    app.dependency_overrides[session_factory] = lambda: sessions
    assert api.get("/ops/summary").status_code == 404
    body = api.get("/ops/summary", headers={"X-Ops-Key": "test-ops"}).json()
    assert body["jobs_by_status"] == {"ACCEPTED": 3}
    assert body["sending_enabled"] is False
