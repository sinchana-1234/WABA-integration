import random
import threading

import pytest
from sqlalchemy import select

from app.domain import Status
from app.integrations.whatsapp_client import SendOutcome
from app.models import Notification
from app.services.alert_processor import AlertProcessor
from app.services.notification_sender import NotificationSender
from tests.conftest import DOCTOR, PATIENT, SOS_TEMPLATES, WA_CONSENT, alert, make_settings


class FakeClient:
    """Mocked Meta API: returns queued outcomes and records what was sent."""
    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.calls = []

    def send_template(self, to_digits, name, language, components, correlation_id):
        self.calls.append((to_digits, name, components, correlation_id))
        if self.outcomes:
            return self.outcomes.pop(0)
        return SendOutcome("accepted", wamid=f"wamid.{len(self.calls)}")


def enqueue(sessions, recipients, templates, clock, alert_id=1, **settings_overrides):
    processor = AlertProcessor(sessions, recipients, templates, make_settings(**settings_overrides), clock)
    processor.process_alert(alert(alert_id, clock))


def sender_for(sessions, recipients, templates, clock, client=None, **overrides):
    settings = make_settings(whatsapp_sending_enabled=client is not None, **overrides)
    return NotificationSender(sessions, recipients, templates, client, settings, clock,
                              sleep=lambda _: None, rng=random.Random(1))


def by_role(sessions):
    with sessions() as s:
        return {n.recipient_role: n for n in s.scalars(select(Notification))}


def test_sending_disabled_is_a_dry_run(sessions, recipients, templates, clock):
    enqueue(sessions, recipients, templates, clock)
    sender = sender_for(sessions, recipients, templates, clock, client=None)
    assert sender.run_once() == 3
    jobs = by_role(sessions)
    assert {n.status for n in jobs.values()} == {Status.DRY_RUN}
    assert jobs["PATIENT"].template_name == "low_l2_patient"


def test_enabled_sending_requires_credentials(sessions, recipients, templates, clock):
    with pytest.raises(ValueError, match="WHATSAPP_ACCESS_TOKEN"):
        sender_for(sessions, recipients, templates, clock, client=FakeClient(), whatsapp_access_token="")


def test_three_jobs_sent_independently(sessions, recipients, templates, clock):
    enqueue(sessions, recipients, templates, clock)
    client = FakeClient(SendOutcome("permanent", error_code=131026, detail="131026: undeliverable"))
    sender_for(sessions, recipients, templates, clock, client).run_once()
    statuses = sorted(n.status for n in by_role(sessions).values())
    assert statuses == [Status.ACCEPTED, Status.ACCEPTED, Status.FAILED]  # one failure does not block others
    assert len(client.calls) == 3
    assert {c[3] for c in client.calls} == {str(n.id) for n in by_role(sessions).values()}


def test_temporary_failure_is_retried_with_backoff(sessions, recipients, templates, clock):
    enqueue(sessions, recipients, templates, clock)
    client = FakeClient(*[SendOutcome("retryable", error_code=130429, detail="rate")] * 3)
    sender = sender_for(sessions, recipients, templates, clock, client)
    sender.run_once()
    jobs = by_role(sessions)
    assert {n.status for n in jobs.values()} == {Status.PENDING}
    assert all(n.next_attempt_at > clock.now for n in jobs.values())
    assert sender.run_once() == 0                     # not due yet
    clock.advance(seconds=20)
    sender.run_once()
    assert {n.status for n in by_role(sessions).values()} == {Status.ACCEPTED}
    assert all(n.attempt_count == 2 for n in by_role(sessions).values())


def test_backoff_grows_and_is_capped(sessions, recipients, templates, clock):
    sender = sender_for(sessions, recipients, templates, clock, retry_base_seconds=10, retry_max_seconds=60)
    assert 5 <= sender.backoff_seconds(1) <= 10
    assert 20 <= sender.backoff_seconds(3) <= 40
    assert 30 <= sender.backoff_seconds(10) <= 60


def test_retries_exhausted_becomes_failed(sessions, recipients, templates, clock):
    enqueue(sessions, recipients, templates, clock, alert_max_age_minutes=600)
    client = FakeClient(*[SendOutcome("retryable", error_code=131000, detail="x")] * 30)
    sender = sender_for(sessions, recipients, templates, clock, client, max_send_attempts=2,
                        alert_max_age_minutes=600)
    sender.run_once()
    clock.advance(minutes=5)
    sender.run_once()
    assert {n.status for n in by_role(sessions).values()} == {Status.FAILED}


def test_retry_that_would_pass_expiry_expires_instead(sessions, recipients, templates, clock):
    enqueue(sessions, recipients, templates, clock)          # expires 29 minutes from now
    client = FakeClient(*[SendOutcome("retryable", error_code=130429, detail="x")] * 3)
    sender = sender_for(sessions, recipients, templates, clock, client, retry_base_seconds=3600,
                        retry_max_seconds=3600)
    sender.run_once()
    assert {n.status for n in by_role(sessions).values()} == {Status.EXPIRED}


def test_job_not_sent_after_expiry(sessions, recipients, templates, clock):
    enqueue(sessions, recipients, templates, clock)
    clock.advance(minutes=40)
    client = FakeClient()
    sender_for(sessions, recipients, templates, clock, client).run_once()
    assert {n.status for n in by_role(sessions).values()} == {Status.EXPIRED}
    assert client.calls == []


def test_invalid_token_pauses_sending(sessions, recipients, templates, clock):
    enqueue(sessions, recipients, templates, clock)
    client = FakeClient(SendOutcome("auth", error_code=190, detail="190: token expired"))
    sender = sender_for(sessions, recipients, templates, clock, client, worker_batch_size=1,
                        auth_failure_pause_seconds=300, alert_max_age_minutes=600)
    sender.run_once()
    assert sender.run_once() == 0                     # paused: nothing else claimed
    assert len(client.calls) == 1


def test_ambiguous_timeout_is_unknown_and_never_resent(sessions, recipients, templates, clock):
    enqueue(sessions, recipients, templates, clock)
    client = FakeClient(*[SendOutcome("unknown", detail="no response: ReadTimeout")] * 3)
    sender = sender_for(sessions, recipients, templates, clock, client)
    sender.run_once()
    clock.advance(minutes=10)
    sender.run_once()
    assert {n.status for n in by_role(sessions).values()} == {Status.UNKNOWN}
    assert len(client.calls) == 3                     # one attempt each, no automatic resend


def test_consent_withdrawn_before_sending_is_rechecked(sessions, directory, recipients, templates, clock):
    enqueue(sessions, recipients, templates, clock)
    directory.consent(PATIENT, WA_CONSENT, withdrawn=True)
    directory.team[PATIENT].discard(DOCTOR)           # doctor reassigned before sending
    client = FakeClient()
    sender_for(sessions, recipients, templates, clock, client).run_once()
    jobs = by_role(sessions)
    assert (jobs["PATIENT"].status, jobs["PATIENT"].skip_reason) == (Status.SKIPPED, "CONSENT_WITHDRAWN")
    assert (jobs["DOCTOR"].status, jobs["DOCTOR"].skip_reason) == (Status.SKIPPED, "NOT_CURRENT_CARE_TEAM")
    assert jobs["DHA"].status == Status.ACCEPTED


def test_restart_recovery_of_stale_jobs(sessions, recipients, templates, clock):
    enqueue(sessions, recipients, templates, clock)
    with sessions.begin() as s:
        a, b, c = s.scalars(select(Notification).order_by(Notification.recipient_role)).all()
        for job, status in ((a, Status.IN_PROGRESS), (b, Status.SUBMITTING)):
            job.status, job.lease_expires_at = status, clock.now
    clock.advance(seconds=1)
    sender = sender_for(sessions, recipients, templates, clock, FakeClient())
    sender.recover_stale()
    with sessions() as s:
        assert s.get(Notification, a.id).status == Status.PENDING   # never reached Meta: retry
        assert s.get(Notification, b.id).status == Status.UNKNOWN   # may have reached Meta: no resend


def test_concurrent_workers_never_claim_the_same_job(sessions, recipients, templates, clock):
    for alert_id in range(1, 6):
        enqueue(sessions, recipients, templates, clock, alert_id=alert_id, repeat_cooldown_minutes=0)
    claimed = []
    barrier = threading.Barrier(3)

    def worker():
        sender = sender_for(sessions, recipients, templates, clock, FakeClient(), worker_batch_size=4)
        barrier.wait()
        claimed.extend(sender.claim())

    threads = [threading.Thread(target=worker) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(claimed) == len(set(claimed)) == 12


def test_dry_run_jobs_are_never_sent_after_sending_is_enabled(sessions, recipients, templates, clock):
    enqueue(sessions, recipients, templates, clock)
    sender_for(sessions, recipients, templates, clock, client=None).run_once()      # dry run
    client = FakeClient()
    assert sender_for(sessions, recipients, templates, clock, client).run_once() == 0  # now live
    assert client.calls == []
    assert {n.status for n in by_role(sessions).values()} == {Status.DRY_RUN}


def test_missing_consent_before_sending_blocks_the_send(sessions, directory, recipients, templates, clock):
    enqueue(sessions, recipients, templates, clock)
    del directory.consents[(PATIENT, WA_CONSENT)]
    client = FakeClient()
    sender_for(sessions, recipients, templates, clock, client).run_once()
    patient = by_role(sessions)["PATIENT"]
    assert (patient.status, patient.skip_reason) == (Status.SKIPPED, "NO_CONSENT")
    assert all(call[0] != "919800000100" for call in client.calls)


def test_sos_alert_is_sent_with_name_reading_threshold_and_time(sessions, recipients, clock):
    from app.services.template_service import TemplateService
    sos = TemplateService.from_dict(SOS_TEMPLATES, "Asia/Kolkata")
    AlertProcessor(sessions, recipients, sos, make_settings(), clock).process_alert(
        alert(1, clock, value=52.0, threshold=70.0))
    client = FakeClient()
    sender_for(sessions, recipients, sos, clock, client).run_once()
    patient_call = next(c for c in client.calls if c[0] == "919800000100")
    assert patient_call[1] == "glixify_sos_alert"
    assert [p["text"] for p in patient_call[2][0]["parameters"]] == \
        ["Test Patient", "52", "70", "22 Dec 2026, 02:29 PM"]
    assert {n.status for n in by_role(sessions).values()} == {Status.ACCEPTED}


def test_template_value_missing_at_send_time_is_skipped_not_sent_blank(sessions, recipients, templates, clock):
    """Jobs queued under the old template mapping; the worker restarts with a template that needs
    the glucose reading, which this alert does not have. Nothing is sent with a blank parameter."""
    from app.services.template_service import TemplateService
    AlertProcessor(sessions, recipients, templates, make_settings(), clock).process_alert(
        alert(1, clock, value=None))
    needs_reading = TemplateService.from_dict({"LOW_L2": {role: {
        "name": f"low_{role.lower()}", "language": "en", "body_parameters": ["glucose_value"]}
        for role in ("PATIENT", "DOCTOR", "DHA")}}, "Asia/Kolkata")
    client = FakeClient()
    sender_for(sessions, recipients, needs_reading, clock, client).run_once()
    assert client.calls == []
    assert {(n.status, n.skip_reason) for n in by_role(sessions).values()} == \
        {(Status.SKIPPED, "TEMPLATE_VALUE_MISSING")}


# --- Webhook arrives before the HTTP send result (race) ------------------------------------

class RacingClient:
    """Delivers a Meta status webhook for the job while the send call is still 'in flight',
    then returns the given HTTP outcome."""
    def __init__(self, status_service, webhook_status, outcome):
        self.status_service, self.webhook_status, self.outcome = status_service, webhook_status, outcome
        self.calls = []

    def send_template(self, to_digits, name, language, components, correlation_id):
        self.calls.append(correlation_id)
        status = {"id": f"wamid.{correlation_id[:8]}", "status": self.webhook_status, "timestamp": "1766390000",
                  "biz_opaque_callback_data": correlation_id}
        if self.webhook_status == "failed":
            status["errors"] = [{"code": 131026, "title": "undeliverable"}]
        self.status_service.handle({"entry": [{"id": "WABA", "changes": [{"field": "messages", "value": {
            "metadata": {"phone_number_id": "PNID"}, "statuses": [status]}}]}]})
        return self.outcome


def race(sessions, recipients, templates, clock, webhook_status, outcome):
    from app.services.status_service import StatusService
    enqueue(sessions, recipients, templates, clock)
    client = RacingClient(StatusService(sessions, make_settings(), clock), webhook_status, outcome)
    sender = sender_for(sessions, recipients, templates, clock, client)
    sender.run_once()
    clock.advance(minutes=10)
    sender.run_once()                                    # nothing may be retried
    return client, by_role(sessions)


@pytest.mark.parametrize("webhook_status,expected", [("sent", Status.SENT), ("delivered", Status.DELIVERED),
                                                      ("read", Status.READ)])
def test_timeout_after_delivery_evidence_does_not_overwrite_it(sessions, recipients, templates, clock,
                                                               webhook_status, expected):
    client, jobs = race(sessions, recipients, templates, clock, webhook_status,
                        SendOutcome("unknown", detail="no response: ReadTimeout"))
    assert {n.status for n in jobs.values()} == {expected}
    assert len(client.calls) == 3                        # one call per job, no retry


def test_retryable_error_after_delivery_evidence_schedules_no_retry(sessions, recipients, templates, clock):
    client, jobs = race(sessions, recipients, templates, clock, "delivered",
                        SendOutcome("retryable", error_code=131000, detail="131000: something went wrong"))
    assert {n.status for n in jobs.values()} == {Status.DELIVERED}
    assert {n.attempt_count for n in jobs.values()} == {1}
    assert len(client.calls) == 3


def test_accepted_response_after_failed_webhook_keeps_failed(sessions, recipients, templates, clock):
    client, jobs = race(sessions, recipients, templates, clock, "failed",
                        SendOutcome("accepted", wamid="wamid.from-response"))
    assert {n.status for n in jobs.values()} == {Status.FAILED}
    assert all(n.wamid and n.accepted_at for n in jobs.values())


def test_accepted_response_after_delivered_webhook_keeps_delivered(sessions, recipients, templates, clock):
    _, jobs = race(sessions, recipients, templates, clock, "delivered", SendOutcome("accepted", wamid="w"))
    assert {n.status for n in jobs.values()} == {Status.DELIVERED}


# --- Leases ---------------------------------------------------------------------------------

def test_job_being_checked_is_not_recovered_even_if_its_lease_expires(sessions, directory, recipients,
                                                                      templates, clock):
    enqueue(sessions, recipients, templates, clock)
    sender = sender_for(sessions, recipients, templates, clock, FakeClient(), worker_batch_size=1)
    [job_id] = sender.claim()
    with sessions.begin() as s:
        s.get(Notification, job_id).lease_expires_at = clock.now   # lease already expired
    clock.advance(seconds=1)

    entered, release = threading.Event(), threading.Event()
    original = directory.get_person

    def slow_get_person(user_id):
        entered.set()
        release.wait(5)                                  # a slow Glixify lookup
        return original(user_id)

    directory.get_person = slow_get_person
    worker = threading.Thread(target=sender.process, args=(job_id,))
    worker.start()
    entered.wait(5)
    sender_for(sessions, recipients, templates, clock, FakeClient()).recover_stale()  # a second worker
    with sessions() as s:
        assert s.get(Notification, job_id).status == Status.IN_PROGRESS            # not reset
    release.set()
    worker.join()
    with sessions() as s:
        assert s.get(Notification, job_id).status == Status.ACCEPTED


def test_lease_shorter_than_two_send_timeouts_is_rejected(sessions, recipients, templates, clock):
    with pytest.raises(ValueError, match="JOB_LEASE_SECONDS"):
        sender_for(sessions, recipients, templates, clock, None, job_lease_seconds=15,
                   whatsapp_http_timeout_seconds=10)


# --- Test-recipient allowlist ---------------------------------------------------------------

def _allowlisted(directory, recipients_list):
    from app.services.recipient_service import RecipientService
    settings = make_settings(whatsapp_restrict_to_test_recipients=True, whatsapp_test_recipients=recipients_list)
    return RecipientService(directory, settings)


def test_allowlist_on_and_empty_means_nobody_is_messaged(sessions, directory, templates, clock):
    recipients = _allowlisted(directory, "")
    enqueue(sessions, recipients, templates, clock)
    assert {n.skip_reason for n in by_role(sessions).values()} == {"NOT_A_TEST_RECIPIENT"}


def test_allowlist_lets_only_approved_numbers_through(sessions, directory, templates, clock):
    recipients = _allowlisted(directory, "+919800000100")          # the patient only
    enqueue(sessions, recipients, templates, clock)
    client = FakeClient()
    sender_for(sessions, recipients, templates, clock, client).run_once()
    jobs = by_role(sessions)
    assert jobs["PATIENT"].status == Status.ACCEPTED
    assert {jobs["DOCTOR"].skip_reason, jobs["DHA"].skip_reason} == {"NOT_A_TEST_RECIPIENT"}
    assert [c[0] for c in client.calls] == ["919800000100"]


def test_number_removed_from_allowlist_before_sending_is_blocked(sessions, directory, templates, clock):
    enqueue(sessions, _allowlisted(directory, "+919800000100"), templates, clock)
    client = FakeClient()
    sender_for(sessions, _allowlisted(directory, ""), templates, clock, client).run_once()
    assert by_role(sessions)["PATIENT"].skip_reason == "NOT_A_TEST_RECIPIENT"
    assert client.calls == []
