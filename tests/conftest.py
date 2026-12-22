"""Test fixtures. Tests need a PostgreSQL database (TEST_DATABASE_URL); Glixify and Meta are faked."""
import os
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import create_engine, make_url, text
from sqlalchemy.orm import sessionmaker

from app.config import Settings
from app.database import make_service_engine
from app.integrations.alert_source import AlertPage, SourceAlert
from app.integrations.glixify_directory import ConsentRecord, Person
from app.models import Base
from app.services.recipient_service import RecipientService
from app.services.template_service import TemplateService



TEST_DB_MARKER = "glixify-whatsapp-disposable-test-db"
TEST_SCHEMA = "whatsapp_notify"     # tests use the same schema as the application
_checked: dict[str, str] = {}


def require_test_database(env_name: str) -> str:
    """Tests drop and recreate tables, so a database is used only if ALL of these hold:
    1. its URL is given explicitly in `env_name` (there is no default);
    2. its name contains 'test';
    3. someone deliberately marked it disposable with
       COMMENT ON DATABASE <name> IS 'glixify-whatsapp-disposable-test-db';
    4. it holds no tables other than this service's own (plus alembic_version), in any schema.
    """
    if env_name in _checked:
        return _checked[env_name]
    url = os.environ.get(env_name)
    if not url:
        pytest.fail(f"Set {env_name} to a dedicated disposable PostgreSQL test database (see README)",
                    pytrace=False)
    name = make_url(url).database or ""
    if "test" not in name:
        pytest.fail(f"{env_name}: database name must contain 'test'", pytrace=False)
    engine = create_engine(url)
    try:
        with engine.connect() as conn:
            marker = conn.execute(text(
                "SELECT shobj_description(oid, 'pg_database') FROM pg_database "
                "WHERE datname = current_database()")).scalar()
            tables = set(conn.execute(text(
                "SELECT table_schema || '.' || table_name FROM information_schema.tables "
                "WHERE table_schema NOT IN ('pg_catalog', 'information_schema')")).scalars())
    finally:
        engine.dispose()
    if marker != TEST_DB_MARKER:
        pytest.fail(f"{env_name}: database {name!r} is not marked disposable. If it really is, run: "
                    f"COMMENT ON DATABASE {name} IS '{TEST_DB_MARKER}';", pytrace=False)
    allowed = {f"{TEST_SCHEMA}.{t}" for t in Base.metadata.tables} | {f"{TEST_SCHEMA}.alembic_version"}
    foreign = sorted(tables - allowed)
    if foreign:
        pytest.fail(f"{env_name}: database {name!r} contains other tables ({', '.join(foreign[:5])}); "
                    "refusing to modify it", pytrace=False)
    _checked[env_name] = url
    return url


WA_CONSENT = "WHATSAPP_NOTIFICATION"
DISCLOSURE = "WHATSAPP_PATIENT_DISCLOSURE"
PATIENT, DOCTOR, DHA = 100, 200, 300


def make_settings(**overrides) -> Settings:
    values = dict(
        database_url="postgresql+psycopg://not-used-in-tests/x", glixify_mysql_url="mysql+pymysql://not-used-in-tests/x",
        phone_hash_key="test-hash-key", eligible_alert_levels="LOW_L2,VERY_HIGH",
        alert_max_age_minutes=30, repeat_cooldown_minutes=60,
        whatsapp_consent_type=WA_CONSENT, patient_disclosure_consent_type=DISCLOSURE,
        meta_graph_api_version="v23.0", whatsapp_access_token="test-token",
        whatsapp_phone_number_id="PNID", whatsapp_business_account_id="WABA",
        meta_app_secret="test-app-secret", whatsapp_webhook_verify_token="test-verify",
        whatsapp_max_sends_per_second=1000, ops_api_key="test-ops",
        whatsapp_restrict_to_test_recipients=False,
    )
    values.update(overrides)
    return Settings(_env_file=None, **values)


class Clock:
    def __init__(self, start: datetime):
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kwargs) -> None:
        self.now += timedelta(**kwargs)


class FakeDirectory:
    """Stands in for Glixify MySQL: people, current care teams and consent."""
    def __init__(self):
        self.people: dict[int, Person] = {}
        self.team: dict[int, set[int]] = {}
        self.consents: dict[tuple[int, str], ConsentRecord] = {}

    def add(self, user_id, role_id, phone, status=1):
        self.people[user_id] = Person(user_id, role_id, status, phone)

    def consent(self, user_id, ctype, accepted=True, withdrawn=False):
        self.consents[(user_id, ctype)] = ConsentRecord(
            user_id * 10, accepted, datetime(2026, 12, 1, tzinfo=UTC),
            datetime(2026, 12, 20, tzinfo=UTC) if withdrawn else None)

    def get_person(self, user_id):
        return self.people.get(user_id)

    def current_care_team(self, patient_id):
        return [self.people[u] for u in sorted(self.team.get(patient_id, set()))]

    def is_current_care_team(self, patient_id, staff_user_id):
        return staff_user_id in self.team.get(patient_id, set())

    def active_users_with_number(self, mobile_number):
        return sum(1 for p in self.people.values() if p.mobile_number == mobile_number and p.status == 1)

    def get_consent(self, user_id, consent_type):
        return self.consents.get((user_id, consent_type))


class FakeSource:
    """Follows the adapter contract, including re-checking the last `overlap` ids."""
    name = "fake"

    def __init__(self, alerts=(), overlap=0):
        self.alerts = list(alerts)
        self.overlap = overlap

    def high_water_mark(self):
        return str(max((int(a.source_alert_id) for a in self.alerts), default=0))

    def fetch_after(self, cursor, baseline, limit):
        floor = max(int(cursor) - self.overlap, int(baseline))   # never at or before the baseline
        items = sorted((a for a in self.alerts if int(a.source_alert_id) > floor),
                       key=lambda a: int(a.source_alert_id))[:limit]
        next_cursor = str(max([int(cursor)] + [int(a.source_alert_id) for a in items]))
        return AlertPage(items, next_cursor, has_more=len(items) == limit)


ALL_TEMPLATES = {
    level: {role: {"name": f"{level.lower()}_{role.lower()}", "language": "en",
                   "body_parameters": ["alert_reference"]} for role in ("PATIENT", "DOCTOR", "DHA")}
    for level in ("LOW_L2", "VERY_HIGH")
}


@pytest.fixture(scope="session")
def engine():
    url = require_test_database("TEST_DATABASE_URL")
    setup = create_engine(url)
    with setup.begin() as conn:       # only ever inside a verified disposable test database
        conn.execute(text(f"CREATE SCHEMA IF NOT EXISTS {TEST_SCHEMA}"))
    setup.dispose()
    eng = make_service_engine(url, TEST_SCHEMA)
    Base.metadata.drop_all(eng)
    Base.metadata.create_all(eng)
    yield eng
    Base.metadata.drop_all(eng)
    eng.dispose()


@pytest.fixture
def sessions(engine):
    tables = ", ".join(t.name for t in Base.metadata.sorted_tables)
    with engine.begin() as conn:
        conn.execute(text(f"TRUNCATE {tables} RESTART IDENTITY CASCADE"))
    return sessionmaker(engine, expire_on_commit=False)


@pytest.fixture
def clock():
    return Clock(datetime(2026, 12, 22, 9, 0, tzinfo=UTC))


@pytest.fixture
def directory():
    """Patient 100 with doctor 200 and DHA 300, everyone active and consenting."""
    d = FakeDirectory()
    d.add(PATIENT, 1, "+919800000100")
    d.add(DOCTOR, 2, "+919800000200")
    d.add(DHA, 3, "+919800000300")
    d.team[PATIENT] = {DOCTOR, DHA}
    for uid in (PATIENT, DOCTOR, DHA):
        d.consent(uid, WA_CONSENT)
    d.consent(PATIENT, DISCLOSURE)
    return d


@pytest.fixture
def settings():
    return make_settings()


@pytest.fixture
def templates():
    return TemplateService.from_dict(ALL_TEMPLATES, "Asia/Kolkata")


@pytest.fixture
def recipients(directory, settings):
    return RecipientService(directory, settings)


def alert(alert_id, clock, level="LOW_L2", patient=PATIENT, minutes_ago=1, value=48.0):
    return SourceAlert(source_alert_id=str(alert_id), patient_id=patient, glucose_level=level,
                       alert_created_at=clock.now - timedelta(minutes=minutes_ago), glucose_value=value)
