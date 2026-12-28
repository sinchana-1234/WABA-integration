"""POST /api/v1/glucose-alerts: authentication, validation, durable acceptance, duplicates, conflicts,
and failures the Glixify backend must retry. Glixify MySQL is replaced by the test directory."""
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError

from app.api import alerts as alerts_api
from app.config import get_settings
from app.main import app
from app.models import Notification, ProcessedAlert
from app.services.alert_processor import AlertProcessor
from app.services.recipient_service import RecipientService
from tests.conftest import PATIENT, make_settings

KEY = "test-alert-key-0123456789abcdef0123"
AUTH = {"Authorization": f"Bearer {KEY}"}


@pytest.fixture
def intake(sessions, recipients, templates, clock, monkeypatch):
    """Returns a function that sets up the endpoint with given settings and recipient service.
    Only the factory the endpoint calls is replaced, so its own "not ready" handling is exercised."""
    def configure(recipient_service=None, **overrides):
        settings = make_settings(**{"alert_api_key": KEY, **overrides})
        app.dependency_overrides[get_settings] = lambda: settings
        monkeypatch.setattr(alerts_api, "alert_processor", lambda: AlertProcessor(
            sessions, recipient_service or recipients, templates, settings, clock))
        return TestClient(app)
    yield configure
    app.dependency_overrides.clear()


def body(clock, alert_id="48213", **changes):
    payload = {"alert_id": alert_id, "patient_user_id": PATIENT, "glucose_level": "LOW_L2",
               "glucose_value": 52, "alert_created_at": (clock.now - timedelta(minutes=1)).isoformat()}
    payload.update(changes)
    return payload


def stored(sessions):
    with sessions() as s:
        return (s.scalar(select(func.count()).select_from(ProcessedAlert)),
                s.scalar(select(func.count()).select_from(Notification)))


def test_accepted_alert_is_stored_and_queued_before_answering(intake, sessions, clock):
    response = intake().post("/api/v1/glucose-alerts", json=body(clock), headers=AUTH)
    assert (response.status_code, response.json()) == (202, {"status": "accepted", "alert_id": "48213"})
    assert stored(sessions) == (1, 3)   # patient, doctor and DHA jobs committed before the answer


def test_numeric_alert_id_is_accepted_as_text(intake, sessions, clock):
    response = intake().post("/api/v1/glucose-alerts", json=body(clock, alert_id=48214), headers=AUTH)
    assert response.json() == {"status": "accepted", "alert_id": "48214"}


def test_identical_resubmission_returns_duplicate(intake, sessions, clock):
    client = intake()
    client.post("/api/v1/glucose-alerts", json=body(clock), headers=AUTH)
    again = client.post("/api/v1/glucose-alerts", json=body(clock), headers=AUTH)
    assert (again.status_code, again.json()) == (200, {"status": "duplicate", "alert_id": "48213"})
    assert stored(sessions) == (1, 3)


def test_conflicting_resubmission_is_rejected_and_recorded(intake, sessions, clock):
    client = intake(ops_api_key="test-ops")
    client.post("/api/v1/glucose-alerts", json=body(clock), headers=AUTH)
    clash = client.post("/api/v1/glucose-alerts", json=body(clock, patient_user_id=PATIENT + 1), headers=AUTH)
    assert clash.status_code == 409
    assert clash.json() == {"status": "conflict", "alert_id": "48213", "conflicting_fields": ["patient_user_id"]}
    assert stored(sessions) == (1, 3)
    from app.database import session_factory
    app.dependency_overrides[session_factory] = lambda: sessions
    summary = client.get("/ops/summary", headers={"X-Ops-Key": "test-ops"}).json()
    assert summary["alerts_resubmitted_with_different_details"] == 1


def test_level_not_approved_for_whatsapp_is_accepted_without_jobs(intake, sessions, clock):
    response = intake().post("/api/v1/glucose-alerts", json=body(clock, glucose_level="HIGH"), headers=AUTH)
    assert response.status_code == 202
    assert stored(sessions) == (1, 0)


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer wrong"}, {"Authorization": KEY}])
def test_missing_or_wrong_key_is_rejected_before_validation(intake, sessions, clock, headers):
    response = intake().post("/api/v1/glucose-alerts", json={"not": "valid"}, headers=headers)
    assert response.status_code == 401
    assert stored(sessions) == (0, 0)


def test_endpoint_is_disabled_until_a_key_is_configured(intake, sessions, clock):
    response = intake(alert_api_key="").post("/api/v1/glucose-alerts", json=body(clock), headers=AUTH)
    assert response.status_code == 503
    assert stored(sessions) == (0, 0)


@pytest.mark.parametrize("change", [
    {"alert_id": None},                                   # missing required field
    {"alert_id": "x" * 65},                               # too long
    {"patient_user_id": "abc"},
    {"patient_user_id": 0},
    {"glucose_level": ""},
    {"glucose_level": "LOW L2; drop"},                    # not a classification code
    {"glucose_value": -5},
    {"alert_created_at": "2026-12-22T09:00:00"},          # no time-zone offset
    {"alert_created_at": "yesterday"},
    {"alert_threshold": -1},
    {"alert_threshold": "seventy"},
])
def test_invalid_requests_are_rejected_and_nothing_is_stored(intake, sessions, clock, change):
    payload = {k: v for k, v in body(clock, **change).items() if v is not None}
    response = intake().post("/api/v1/glucose-alerts", json=payload, headers=AUTH)
    assert response.status_code == 422
    assert stored(sessions) == (0, 0)


def test_alert_time_in_the_future_is_rejected(intake, sessions, clock):
    future = (clock.now + timedelta(minutes=10)).isoformat()
    response = intake().post("/api/v1/glucose-alerts", json=body(clock, alert_created_at=future), headers=AUTH)
    assert response.status_code == 422
    assert stored(sessions) == (0, 0)


def test_unapproved_settings_return_503_and_store_nothing(intake, sessions, clock):
    response = intake(eligible_alert_levels="").post("/api/v1/glucose-alerts", json=body(clock), headers=AUTH)
    assert response.status_code == 503
    assert stored(sessions) == (0, 0)


def test_glixify_database_failure_returns_503_then_retry_succeeds(intake, sessions, directory, clock):
    class DownDirectory(type(directory)):
        def current_care_team(self, patient_id):
            raise OperationalError("SELECT ...", {}, ConnectionError("Glixify MySQL unavailable"))

    down = DownDirectory()
    down.__dict__.update(directory.__dict__)
    settings = make_settings(alert_api_key=KEY)
    failing = intake(recipient_service=RecipientService(down, settings))
    assert failing.post("/api/v1/glucose-alerts", json=body(clock), headers=AUTH).status_code == 503
    assert stored(sessions) == (0, 0)          # rolled back: nothing half-stored

    retry = intake().post("/api/v1/glucose-alerts", json=body(clock), headers=AUTH)   # same alert ID
    assert retry.status_code == 202
    assert stored(sessions) == (1, 3)


def test_alert_threshold_is_optional_stored_and_part_of_duplicate_check(intake, sessions, clock):
    client = intake()
    assert client.post("/api/v1/glucose-alerts", json=body(clock, alert_threshold=70), headers=AUTH).status_code == 202
    with sessions() as s:
        assert s.scalar(select(ProcessedAlert.alert_threshold)) == 70
    again = client.post("/api/v1/glucose-alerts", json=body(clock, alert_threshold=70), headers=AUTH)
    assert again.json()["status"] == "duplicate"
    changed = client.post("/api/v1/glucose-alerts", json=body(clock, alert_threshold=80), headers=AUTH)
    assert (changed.status_code, changed.json()["conflicting_fields"]) == (409, ["alert_threshold"])
    without = client.post("/api/v1/glucose-alerts", json=body(clock, alert_id="48299"), headers=AUTH)
    assert without.status_code == 202                       # still optional until the contract is agreed
