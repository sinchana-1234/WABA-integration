import threading
from dataclasses import replace
from datetime import timedelta, timezone

from sqlalchemy import func, select

from app.domain import AlertDecision, IntakeOutcome, Status
from app.models import Notification, NotificationEvent, ProcessedAlert
from app.services.alert_processor import AlertProcessor
from app.services.recipient_service import RecipientService
from tests.conftest import DHA, DISCLOSURE, DOCTOR, PATIENT, SOS_TEMPLATES, WA_CONSENT, alert, make_settings


def make_processor(sessions, recipients, templates, clock, settings=None):
    return AlertProcessor(sessions, recipients, templates, settings or make_settings(), clock)


def jobs(sessions):
    with sessions() as s:
        return {(n.recipient_role, n.recipient_user_id): n for n in s.scalars(select(Notification))}


def count(sessions, model):
    with sessions() as s:
        return s.scalar(select(func.count()).select_from(model))


def test_eligible_alert_creates_three_independent_jobs(sessions, recipients, templates, clock):
    processor = make_processor(sessions, recipients, templates, clock)
    assert processor.process_alert(alert(10, clock)).outcome is IntakeOutcome.ACCEPTED
    created = jobs(sessions)
    assert set(created) == {("PATIENT", PATIENT), ("DOCTOR", DOCTOR), ("DHA", DHA)}
    assert all(n.status == Status.PENDING for n in created.values())
    assert created[("PATIENT", PATIENT)].phone_last4 == "0100"
    assert created[("DOCTOR", DOCTOR)].disclosure_reference == f"consent_master:{PATIENT * 10}"
    assert count(sessions, NotificationEvent) == 3  # audit trail


def test_only_configured_levels_are_eligible(sessions, recipients, templates, clock):
    processor = make_processor(sessions, recipients, templates, clock)
    for alert_id, level in [(11, "LOW_L1"), (12, "HIGH"), (13, None), (14, "VERY_HIGH")]:
        processor.process_alert(alert(alert_id, clock, level=level))
    with sessions() as s:
        decisions = dict(s.execute(select(ProcessedAlert.source_alert_id, ProcessedAlert.decision)).all())
    assert decisions == {"11": AlertDecision.LEVEL_NOT_ELIGIBLE, "12": AlertDecision.LEVEL_NOT_ELIGIBLE,
                         "13": AlertDecision.LEVEL_MISSING, "14": AlertDecision.ELIGIBLE}
    assert count(sessions, Notification) == 3


def test_old_alert_is_recorded_as_expired_without_jobs(sessions, recipients, templates, clock):
    processor = make_processor(sessions, recipients, templates, clock)
    processor.process_alert(alert(20, clock, minutes_ago=45))  # max age is 30 minutes
    with sessions() as s:
        assert s.scalar(select(ProcessedAlert.decision)) == AlertDecision.EXPIRED
    assert count(sessions, Notification) == 0


def test_identical_resubmission_is_a_duplicate(sessions, recipients, templates, clock):
    processor = make_processor(sessions, recipients, templates, clock)
    first = alert(30, clock)
    assert processor.process_alert(first).outcome is IntakeOutcome.ACCEPTED
    assert processor.process_alert(first).outcome is IntakeOutcome.DUPLICATE
    # The same moment written with another time-zone offset is the same alert time.
    ist = timezone(timedelta(hours=5, minutes=30))
    same_moment = replace(first, alert_created_at=first.alert_created_at.astimezone(ist))
    assert processor.process_alert(same_moment).outcome is IntakeOutcome.DUPLICATE
    assert count(sessions, ProcessedAlert) == 1 and count(sessions, Notification) == 3


def test_resubmission_with_different_details_is_rejected_and_recorded(sessions, recipients, templates, clock):
    processor = make_processor(sessions, recipients, templates, clock)
    processor.process_alert(alert(31, clock))
    result = processor.process_alert(alert(31, clock, patient=PATIENT + 1, level="VERY_HIGH"))
    assert result.outcome is IntakeOutcome.CONFLICT
    assert result.conflicting_fields == ("patient_user_id", "glucose_level")
    later = processor.process_alert(alert(31, clock, minutes_ago=2))
    assert later.conflicting_fields == ("alert_created_at",)
    with sessions() as s:
        stored = s.scalar(select(ProcessedAlert))
    assert (stored.patient_id, stored.glucose_level) == (PATIENT, "LOW_L2")   # the first submission stands
    assert (stored.conflict_count, stored.last_conflict_fields) == (2, "alert_created_at")
    assert count(sessions, Notification) == 3                                 # nothing queued for conflicts


def test_alerts_arriving_out_of_order_are_each_processed_once(sessions, recipients, templates, clock):
    processor = make_processor(sessions, recipients, templates, clock)
    processor.process_alert(alert(40, clock))
    processor.process_alert(alert(39, clock, level="VERY_HIGH"))   # a lower ID arriving later
    assert count(sessions, ProcessedAlert) == 2 and count(sessions, Notification) == 6


def test_missing_assignments_are_recorded_and_do_not_block_patient(sessions, directory, recipients, templates, clock):
    directory.team[PATIENT] = set()
    make_processor(sessions, recipients, templates, clock).process_alert(alert(50, clock))
    created = jobs(sessions)
    assert created[("PATIENT", PATIENT)].status == Status.PENDING
    assert created[("DOCTOR", None)].skip_reason == "NO_CURRENT_DOCTOR"
    assert created[("DHA", None)].skip_reason == "NO_CURRENT_DHA"


def test_recipient_problems_are_skipped_with_reasons(sessions, directory, recipients, templates, clock):
    directory.add(DOCTOR, 2, "+919800000200", status=0)            # inactive doctor
    directory.add(DHA, 3, "9800000300")                              # no country code
    directory.consent(PATIENT, WA_CONSENT, withdrawn=True)           # patient withdrew
    make_processor(sessions, recipients, templates, clock).process_alert(alert(60, clock))
    reasons = {k: n.skip_reason for k, n in jobs(sessions).items()}
    assert reasons == {("PATIENT", PATIENT): "CONSENT_WITHDRAWN", ("DOCTOR", DOCTOR): "INACTIVE_USER",
                       ("DHA", DHA): "INVALID_PHONE"}


def test_shared_number_missing_consent_and_disclosure(sessions, directory, recipients, templates, clock):
    directory.add(999, 1, "+919800000100")          # another active user with the patient's number
    del directory.consents[(DOCTOR, WA_CONSENT)]
    del directory.consents[(PATIENT, DISCLOSURE)]
    make_processor(sessions, recipients, templates, clock).process_alert(alert(70, clock))
    reasons = {k: n.skip_reason for k, n in jobs(sessions).items()}
    assert reasons == {("PATIENT", PATIENT): "SHARED_PHONE", ("DOCTOR", DOCTOR): "NO_CONSENT",
                       ("DHA", DHA): "NO_DISCLOSURE_AUTHORIZATION"}


def test_unconfigured_consent_means_nobody_is_messaged(sessions, directory, templates, clock):
    settings = make_settings(whatsapp_consent_type="", patient_disclosure_consent_type="")
    processor = make_processor(sessions, RecipientService(directory, settings), templates, clock, settings)
    processor.process_alert(alert(80, clock))
    assert {n.skip_reason for n in jobs(sessions).values()} == {"CONSENT_NOT_CONFIGURED"}


def test_missing_template_is_a_skip_reason(sessions, recipients, clock):
    from app.services.template_service import TemplateService
    only_patient = TemplateService.from_dict(
        {"LOW_L2": {"PATIENT": {"name": "low_patient", "language": "en"}}}, "Asia/Kolkata")
    make_processor(sessions, recipients, only_patient, clock).process_alert(alert(90, clock))
    reasons = {k[0]: n.skip_reason for k, n in jobs(sessions).items()}
    assert reasons == {"PATIENT": None, "DOCTOR": "TEMPLATE_NOT_CONFIGURED", "DHA": "TEMPLATE_NOT_CONFIGURED"}


def test_template_needing_a_reading_the_alert_lacks_is_skipped(sessions, recipients, clock):
    from app.services.template_service import TemplateService
    needs_reading = TemplateService.from_dict({"LOW_L2": {role: {
        "name": f"low_{role.lower()}", "language": "en", "body_parameters": ["glucose_value", "alert_time"]}
        for role in ("PATIENT", "DOCTOR", "DHA")}}, "Asia/Kolkata")
    processor = make_processor(sessions, recipients, needs_reading, clock)
    processor.process_alert(alert(95, clock, value=None))
    assert {n.skip_reason for n in jobs(sessions).values()} == {"TEMPLATE_VALUE_MISSING"}
    processor.process_alert(alert(96, clock, value=52.0))
    with sessions() as s:
        queued = s.scalars(select(Notification).join(ProcessedAlert)
                           .where(ProcessedAlert.source_alert_id == "96")).all()
    assert {n.status for n in queued} == {Status.PENDING}


def test_repeat_alerts_within_cooldown_are_skipped(sessions, recipients, templates, clock):
    processor = make_processor(sessions, recipients, templates, clock)
    processor.process_alert(alert(100, clock))
    clock.advance(minutes=20)
    processor.process_alert(alert(101, clock))          # still low 20 minutes later
    clock.advance(minutes=50)
    processor.process_alert(alert(102, clock))          # 70 minutes after the first
    with sessions() as s:
        rows = s.execute(select(ProcessedAlert.source_alert_id, Notification.status, Notification.skip_reason)
                         .join(Notification)).all()
    by_alert = {}
    for alert_id, status, reason in rows:
        by_alert.setdefault(alert_id, set()).add((status, reason))
    assert by_alert["101"] == {(Status.SKIPPED, "COOLDOWN")}
    assert by_alert["102"] == {(Status.PENDING, None)}


def test_reassignment_uses_current_care_team(sessions, directory, recipients, templates, clock):
    directory.add(201, 2, "+919800000201")
    directory.consent(201, WA_CONSENT)
    directory.team[PATIENT] = {201, DHA}            # doctor changed from 200 to 201
    make_processor(sessions, recipients, templates, clock).process_alert(alert(110, clock))
    assert ("DOCTOR", 201) in jobs(sessions) and ("DOCTOR", DOCTOR) not in jobs(sessions)


def test_concurrent_submissions_of_the_same_alert_create_one_set_of_jobs(sessions, recipients, templates, clock):
    processor = make_processor(sessions, recipients, templates, clock)
    barrier = threading.Barrier(4)
    outcomes = []

    def worker():
        barrier.wait()
        outcomes.append(processor.process_alert(alert(120, clock)).outcome)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(outcomes) == sorted([IntakeOutcome.ACCEPTED] + [IntakeOutcome.DUPLICATE] * 3)
    assert count(sessions, Notification) == 3


def test_sos_template_is_queued_only_when_name_and_threshold_are_available(sessions, directory, recipients, clock):
    from app.services.template_service import TemplateService
    sos = TemplateService.from_dict(SOS_TEMPLATES, "Asia/Kolkata")
    processor = make_processor(sessions, recipients, sos, clock, make_settings(repeat_cooldown_minutes=0))
    processor.process_alert(alert(130, clock, threshold=70.0))
    assert {n.status for n in jobs(sessions).values()} == {Status.PENDING}
    processor.process_alert(alert(131, clock, level="LOW_L2", threshold=None))   # no threshold sent
    directory.add(PATIENT, 1, "+919800000100", first_name=None, last_name=None)  # no name in Glixify
    processor.process_alert(alert(132, clock, threshold=70.0))
    with sessions() as s:
        reasons = dict(s.execute(select(ProcessedAlert.source_alert_id, Notification.skip_reason)
                                 .join(Notification).where(Notification.recipient_role == "PATIENT")).all())
    assert reasons["131"] == "TEMPLATE_VALUE_MISSING" and reasons["132"] == "TEMPLATE_VALUE_MISSING"
