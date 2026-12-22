import threading

from sqlalchemy import func, select

from app.domain import AlertDecision, Status
from app.models import AlertSyncState, Notification, NotificationEvent, ProcessedAlert
from app.services.alert_processor import AlertProcessor
from tests.conftest import DHA, DISCLOSURE, DOCTOR, PATIENT, WA_CONSENT, FakeSource, alert, make_settings
from app.services.recipient_service import RecipientService


def make_processor(sessions, recipients, templates, clock, settings=None):
    return AlertProcessor(sessions, recipients, templates, settings or make_settings(), clock)


def jobs(sessions):
    with sessions() as s:
        return {(n.recipient_role, n.recipient_user_id): n for n in s.scalars(select(Notification))}


def start(processor, source):
    """First run only stores the high-water mark."""
    assert processor.run_once(source) == 0


def test_first_start_never_processes_history(sessions, recipients, templates, clock):
    source = FakeSource([alert(1, clock), alert(2, clock)])
    processor = make_processor(sessions, recipients, templates, clock)
    start(processor, source)
    with sessions() as s:
        assert s.get(AlertSyncState, "fake").cursor == "2"
        assert s.scalar(select(func.count()).select_from(ProcessedAlert)) == 0
    assert processor.run_once(source) == 0  # nothing new


def test_eligible_alert_creates_three_independent_jobs(sessions, recipients, templates, clock):
    source = FakeSource()
    processor = make_processor(sessions, recipients, templates, clock)
    start(processor, source)
    source.alerts.append(alert(10, clock))
    assert processor.run_once(source) == 1
    created = jobs(sessions)
    assert set(created) == {("PATIENT", PATIENT), ("DOCTOR", DOCTOR), ("DHA", DHA)}
    assert all(n.status == Status.PENDING for n in created.values())
    assert created[("PATIENT", PATIENT)].phone_last4 == "0100"
    assert created[("DOCTOR", DOCTOR)].disclosure_reference == f"consent_master:{PATIENT * 10}"
    with sessions() as s:
        assert s.scalar(select(func.count()).select_from(NotificationEvent)) == 3  # audit trail
        assert s.get(AlertSyncState, "fake").cursor == "10"


def test_only_configured_levels_are_eligible(sessions, recipients, templates, clock):
    source = FakeSource()
    processor = make_processor(sessions, recipients, templates, clock)
    start(processor, source)
    source.alerts += [alert(11, clock, level="LOW_L1"), alert(12, clock, level="HIGH"),
                      alert(13, clock, level=None), alert(14, clock, level="VERY_HIGH")]
    processor.run_once(source)
    with sessions() as s:
        decisions = dict(s.execute(select(ProcessedAlert.source_alert_id, ProcessedAlert.decision)).all())
        assert decisions == {"11": AlertDecision.LEVEL_NOT_ELIGIBLE, "12": AlertDecision.LEVEL_NOT_ELIGIBLE,
                             "13": AlertDecision.LEVEL_MISSING, "14": AlertDecision.ELIGIBLE}
        assert s.scalar(select(func.count()).select_from(Notification)) == 3


def test_old_alert_is_recorded_as_expired_without_jobs(sessions, recipients, templates, clock):
    source = FakeSource()
    processor = make_processor(sessions, recipients, templates, clock)
    start(processor, source)
    source.alerts.append(alert(20, clock, minutes_ago=45))  # max age is 30 minutes
    processor.run_once(source)
    with sessions() as s:
        assert s.scalar(select(ProcessedAlert.decision)) == AlertDecision.EXPIRED
        assert s.scalar(select(func.count()).select_from(Notification)) == 0


def test_reread_and_out_of_order_alerts_are_processed_once(sessions, recipients, templates, clock):
    source = FakeSource()
    processor = make_processor(sessions, recipients, templates, clock)
    start(processor, source)
    source.alerts.append(alert(30, clock))
    processor.run_once(source)
    # Same alert delivered again by an overlapping read, plus a late-arriving lower id.
    assert processor.process_alert("fake", alert(30, clock)) is False
    assert processor.process_alert("fake", alert(29, clock, level="VERY_HIGH")) is True
    with sessions() as s:
        assert s.scalar(select(func.count()).select_from(ProcessedAlert)) == 2
        assert s.scalar(select(func.count()).select_from(Notification)) == 6


def test_restart_continues_from_checkpoint_with_paging(sessions, recipients, templates, clock):
    source = FakeSource()
    settings = make_settings(alert_page_size=2, repeat_cooldown_minutes=0)
    make_processor(sessions, recipients, templates, clock, settings).run_once(source)
    source.alerts += [alert(i, clock) for i in range(41, 46)]
    assert make_processor(sessions, recipients, templates, clock, settings).run_once(source) == 5
    source.alerts.append(alert(46, clock))
    # A new processor instance (e.g. after a restart) resumes after alert 45.
    assert make_processor(sessions, recipients, templates, clock, settings).run_once(source) == 1


def test_missing_assignments_are_recorded_and_do_not_block_patient(sessions, directory, recipients, templates, clock):
    directory.team[PATIENT] = set()
    source = FakeSource()
    processor = make_processor(sessions, recipients, templates, clock)
    start(processor, source)
    source.alerts.append(alert(50, clock))
    processor.run_once(source)
    created = jobs(sessions)
    assert created[("PATIENT", PATIENT)].status == Status.PENDING
    assert created[("DOCTOR", None)].skip_reason == "NO_CURRENT_DOCTOR"
    assert created[("DHA", None)].skip_reason == "NO_CURRENT_DHA"


def test_recipient_problems_are_skipped_with_reasons(sessions, directory, recipients, templates, clock):
    directory.add(DOCTOR, 2, "+919800000200", status=0)            # inactive doctor
    directory.add(DHA, 3, "9800000300")                              # no country code
    directory.consent(PATIENT, WA_CONSENT, withdrawn=True)           # patient withdrew
    source = FakeSource()
    processor = make_processor(sessions, recipients, templates, clock)
    start(processor, source)
    source.alerts.append(alert(60, clock))
    processor.run_once(source)
    reasons = {k: n.skip_reason for k, n in jobs(sessions).items()}
    assert reasons == {("PATIENT", PATIENT): "CONSENT_WITHDRAWN", ("DOCTOR", DOCTOR): "INACTIVE_USER",
                       ("DHA", DHA): "INVALID_PHONE"}


def test_shared_number_missing_consent_and_disclosure(sessions, directory, recipients, templates, clock):
    directory.add(999, 1, "+919800000100")          # another active user with the patient's number
    del directory.consents[(DOCTOR, WA_CONSENT)]
    source = FakeSource()
    processor = make_processor(sessions, recipients, templates, clock)
    start(processor, source)
    source.alerts.append(alert(70, clock))
    del directory.consents[(PATIENT, DISCLOSURE)]
    processor.run_once(source)
    reasons = {k: n.skip_reason for k, n in jobs(sessions).items()}
    assert reasons == {("PATIENT", PATIENT): "SHARED_PHONE", ("DOCTOR", DOCTOR): "NO_CONSENT",
                       ("DHA", DHA): "NO_DISCLOSURE_AUTHORIZATION"}


def test_unconfigured_consent_means_nobody_is_messaged(sessions, directory, templates, clock):
    settings = make_settings(whatsapp_consent_type="", patient_disclosure_consent_type="")
    processor = make_processor(sessions, RecipientService(directory, settings), templates, clock, settings)
    source = FakeSource()
    start(processor, source)
    source.alerts.append(alert(80, clock))
    processor.run_once(source)
    assert {n.skip_reason for n in jobs(sessions).values()} == {"CONSENT_NOT_CONFIGURED"}


def test_missing_template_is_a_skip_reason(sessions, recipients, clock):
    from app.services.template_service import TemplateService
    only_patient = TemplateService.from_dict(
        {"LOW_L2": {"PATIENT": {"name": "low_patient", "language": "en"}}}, "Asia/Kolkata")
    processor = make_processor(sessions, recipients, only_patient, clock)
    source = FakeSource()
    start(processor, source)
    source.alerts.append(alert(90, clock))
    processor.run_once(source)
    reasons = {k[0]: n.skip_reason for k, n in jobs(sessions).items()}
    assert reasons == {"PATIENT": None, "DOCTOR": "TEMPLATE_NOT_CONFIGURED", "DHA": "TEMPLATE_NOT_CONFIGURED"}


def test_repeat_alerts_within_cooldown_are_skipped(sessions, recipients, templates, clock):
    processor = make_processor(sessions, recipients, templates, clock)
    source = FakeSource()
    start(processor, source)
    source.alerts.append(alert(100, clock))
    processor.run_once(source)
    clock.advance(minutes=20)
    source.alerts.append(alert(101, clock))          # still low 20 minutes later
    processor.run_once(source)
    clock.advance(minutes=50)
    source.alerts.append(alert(102, clock))          # 70 minutes after the first
    processor.run_once(source)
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
    processor = make_processor(sessions, recipients, templates, clock)
    source = FakeSource()
    start(processor, source)
    source.alerts.append(alert(110, clock))
    processor.run_once(source)
    assert ("DOCTOR", 201) in jobs(sessions) and ("DOCTOR", DOCTOR) not in jobs(sessions)


def test_concurrent_processing_of_the_same_alert_creates_one_set_of_jobs(sessions, recipients, templates, clock):
    processor = make_processor(sessions, recipients, templates, clock)
    barrier = threading.Barrier(4)
    results = []

    def worker():
        barrier.wait()
        results.append(processor.process_alert("fake", alert(120, clock)))

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(results) == [False, False, False, True]
    with sessions() as s:
        assert s.scalar(select(func.count()).select_from(Notification)) == 3


def test_rechecking_recent_alerts_never_reaches_history(sessions, recipients, templates, clock):
    # Five recent alerts exist before the service's first start; the adapter re-checks the last 3 ids.
    source = FakeSource([alert(i, clock) for i in range(1, 6)], overlap=3)
    processor = make_processor(sessions, recipients, templates, clock)
    start(processor, source)
    source.alerts.append(alert(6, clock))
    assert processor.run_once(source) == 1
    with sessions() as s:
        assert s.scalars(select(ProcessedAlert.source_alert_id)).all() == ["6"]
        assert s.get(AlertSyncState, "fake").baseline_cursor == "5"
