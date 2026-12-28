"""Settings loading and Windows-relevant time-zone handling."""
import zoneinfo
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.config import Settings
from app.services.template_service import TemplateService

ENV_EXAMPLE = Path(__file__).resolve().parents[1] / ".env.example"


def test_env_example_loads_and_empty_values_mean_not_set(monkeypatch):
    monkeypatch.setenv("PHONE_HASH_KEY", "x")  # the one required value left blank in the example
    s = Settings(_env_file=ENV_EXAMPLE)
    assert s.alert_max_age_minutes is None and s.repeat_cooldown_minutes is None
    assert s.whatsapp_consent_type == "" and s.eligible_levels == set()
    assert s.whatsapp_sending_enabled is False
    assert s.whatsapp_restrict_to_test_recipients is True and s.test_recipient_digits == set()
    assert s.database_schema == "whatsapp_notify"
    assert s.missing_alert_settings() == ["ELIGIBLE_ALERT_LEVELS", "ALERT_MAX_AGE_MINUTES",
                                          "REPEAT_COOLDOWN_MINUTES"]


def test_empty_required_secret_is_rejected(monkeypatch):
    monkeypatch.delenv("PHONE_HASH_KEY", raising=False)
    with pytest.raises(ValidationError, match="phone_hash_key"):
        Settings(_env_file=ENV_EXAMPLE)


@pytest.mark.parametrize("schema", ["public", "pg_temp", "information_schema", "Whatsapp", "a-b", "x;drop", ""])
def test_database_schema_must_be_a_dedicated_plain_name(schema):
    with pytest.raises(ValidationError, match="DATABASE_SCHEMA"):
        Settings(_env_file=None, database_url="x", phone_hash_key="x", database_schema=schema)


def test_database_schema_defaults_to_whatsapp_notify():
    assert Settings(_env_file=None, database_url="x", phone_hash_key="x").database_schema == "whatsapp_notify"


def test_pasted_credentials_are_stripped_of_surrounding_whitespace(monkeypatch):
    """A trailing newline in the token makes the HTTP layer refuse the request locally, which the
    client would record as an UNKNOWN outcome; padded IDs would break the Graph API URL."""
    monkeypatch.setenv("WHATSAPP_ACCESS_TOKEN", " EAAtoken\r\n")
    s = Settings(_env_file=None, database_url="x", phone_hash_key="x", whatsapp_phone_number_id="123 \n",
                 whatsapp_business_account_id=" 456", meta_graph_api_version="v23.0 ",
                 meta_app_secret="secret\n", whatsapp_webhook_verify_token=" verify", alert_api_key="key \n")
    assert s.whatsapp_access_token == "EAAtoken"
    assert (s.whatsapp_phone_number_id, s.whatsapp_business_account_id, s.meta_graph_api_version) == \
        ("123", "456", "v23.0")
    assert (s.meta_app_secret, s.whatsapp_webhook_verify_token, s.alert_api_key) == ("secret", "verify", "key")


def test_whitespace_only_token_counts_as_missing(monkeypatch):
    monkeypatch.setenv("WHATSAPP_ACCESS_TOKEN", "  \n")
    s = Settings(_env_file=None, database_url="x", phone_hash_key="x")
    assert "WHATSAPP_ACCESS_TOKEN" in s.missing_sending_settings()


def test_invalid_test_recipient_number_stops_start_up():
    s = Settings(_env_file=None, database_url="x", phone_hash_key="x", whatsapp_test_recipients="+919800000100,98000")
    with pytest.raises(ValueError, match="WHATSAPP_TEST_RECIPIENTS"):
        s.test_recipient_digits


def test_timezone_works_without_system_timezone_data():
    """Windows has no system time-zone database; the tzdata package must supply it."""
    zoneinfo.reset_tzpath(to=[])          # hide /usr/share/zoneinfo, as on Windows
    try:
        assert str(zoneinfo.ZoneInfo.no_cache("Asia/Kolkata")) == "Asia/Kolkata"
        TemplateService.from_dict({}, "Asia/Kolkata")
    finally:
        zoneinfo.reset_tzpath()


# --- Database connection settings (DB_* / MYSQL_* or full URLs) ---------------------------
from sqlalchemy.engine import make_url  # noqa: E402

DB_ENV = ("DATABASE_URL", "DB_HOST", "DB_PORT", "DB_NAME", "DB_USER", "DB_PASSWORD",
          "GLIXIFY_MYSQL_URL", "MYSQL_HOST", "MYSQL_PORT", "MYSQL_DATABASE", "MYSQL_USERNAME",
          "MYSQL_PASSWORD")
# Synthetic: every character that would break a hand-written URL, plus quotes and a space.
TRICKY_PASSWORD = "Pa$$:w/rd@#?%&=!()*+ 'q\"~"


@pytest.fixture
def no_db_env(monkeypatch):
    """Database variables from the developer's own shell must not leak into these tests."""
    for name in DB_ENV:
        monkeypatch.delenv(name, raising=False)


def settings_with(**values) -> Settings:
    return Settings(_env_file=None, phone_hash_key="x", **values)


PG_PARTS = dict(db_host="localhost", db_name="mobile_metrics", db_user="wa_app", db_password=TRICKY_PASSWORD)
MYSQL_PARTS = dict(mysql_host="localhost", mysql_database="revival_dev", mysql_username="wa_readonly",
                   mysql_password=TRICKY_PASSWORD)


def test_urls_are_built_from_separate_settings_and_passwords_survive_unchanged(no_db_env):
    s = settings_with(**PG_PARTS, **MYSQL_PARTS)
    pg, mysql = make_url(s.database_url), make_url(s.glixify_mysql_url)
    assert (pg.drivername, pg.host, pg.port, pg.database, pg.username) == \
        ("postgresql+psycopg", "localhost", 5432, "mobile_metrics", "wa_app")
    assert (mysql.drivername, mysql.host, mysql.port, mysql.database, mysql.username) == \
        ("mysql+pymysql", "localhost", 3306, "revival_dev", "wa_readonly")
    assert pg.password == TRICKY_PASSWORD and mysql.password == TRICKY_PASSWORD
    assert s.database_schema == "whatsapp_notify"


def test_glixify_variable_names_are_read_from_the_environment(no_db_env, monkeypatch):
    for name, value in {"DB_HOST": "localhost", "DB_PORT": "5433", "DB_NAME": "mobile_metrics",
                        "DB_USER": "wa_app", "DB_PASSWORD": TRICKY_PASSWORD,
                        "MYSQL_HOST": "localhost", "MYSQL_PORT": "3307", "MYSQL_DATABASE": "revival_dev",
                        "MYSQL_USERNAME": "wa_readonly", "MYSQL_PASSWORD": TRICKY_PASSWORD}.items():
        monkeypatch.setenv(name, value)
    s = Settings(_env_file=None, phone_hash_key="x")
    assert make_url(s.database_url).port == 5433 and make_url(s.glixify_mysql_url).port == 3307
    assert make_url(s.database_url).password == TRICKY_PASSWORD


def test_special_character_password_in_a_dotenv_file(no_db_env, tmp_path):
    env = tmp_path / ".env"
    env.write_text("DB_HOST=localhost\nDB_NAME=mobile_metrics\nDB_USER=wa_app\n"
                   "DB_PASSWORD=Ex4mple!@9$)(*k:/?%&=\nPHONE_HASH_KEY=x\n", encoding="utf-8")
    assert make_url(Settings(_env_file=env).database_url).password == "Ex4mple!@9$)(*k:/?%&="


def test_full_urls_still_work_on_their_own(no_db_env):
    s = settings_with(database_url="postgresql+psycopg://u:p@localhost/mobile_metrics",
                      glixify_mysql_url="mysql+pymysql://r:p@localhost/revival_dev")
    assert s.database_url == "postgresql+psycopg://u:p@localhost/mobile_metrics"
    assert s.glixify_mysql_url == "mysql+pymysql://r:p@localhost/revival_dev"


@pytest.mark.parametrize("values,expected", [
    (dict(database_url="postgresql+psycopg://u:p@h/d", db_host="localhost"), "DB_HOST"),
    (dict(**PG_PARTS, glixify_mysql_url="mysql+pymysql://r:p@h/d", mysql_host="localhost"), "MYSQL_HOST"),
])
def test_both_forms_for_one_database_are_refused(no_db_env, values, expected):
    with pytest.raises(ValidationError, match=f"not both.*{expected}"):
        settings_with(**values)


def test_postgres_connection_is_required(no_db_env):
    with pytest.raises(ValidationError, match="DB_HOST, DB_NAME, DB_USER, DB_PASSWORD.*DATABASE_URL"):
        settings_with()


@pytest.mark.parametrize("drop,missing", [
    ("db_password", "DB_PASSWORD"), ("db_host", "DB_HOST"), ("db_name", "DB_NAME"), ("db_user", "DB_USER"),
])
def test_incomplete_postgres_settings_list_what_is_missing(no_db_env, drop, missing):
    values = {k: v for k, v in PG_PARTS.items() if k != drop}
    with pytest.raises(ValidationError, match=f"missing {missing}"):
        settings_with(**values)


def test_incomplete_mysql_settings_are_refused_and_absent_ones_reported(no_db_env):
    with pytest.raises(ValidationError, match="missing MYSQL_PASSWORD"):
        settings_with(**PG_PARTS, **{k: v for k, v in MYSQL_PARTS.items() if k != "mysql_password"})
    s = settings_with(**PG_PARTS)                       # no MySQL settings at all: start-up allowed
    assert s.glixify_mysql_url == ""
    assert s.missing_alert_settings()[0].startswith("MYSQL_HOST")


@pytest.mark.parametrize("port", ["0", "70000", "abc"])
def test_invalid_port_is_refused(no_db_env, port):
    with pytest.raises(ValidationError, match="db_port"):
        settings_with(**PG_PARTS, db_port=port)


def test_passwords_never_appear_in_errors_or_repr(no_db_env):
    secret = "Synthetic-S3cret$Value"
    for values in (dict(PG_PARTS, db_password=secret, db_name=""),                      # incomplete
                   dict(PG_PARTS, db_password=secret, database_url=f"postgresql+psycopg://u:{secret}@h/d"),
                   dict(PG_PARTS, db_password=secret, db_port="abc")):                  # bad type
        with pytest.raises(ValidationError) as error:
            settings_with(**values)
        assert secret not in str(error.value)
    s = settings_with(**dict(PG_PARTS, db_password=secret), **dict(MYSQL_PARTS, mysql_password=secret))
    assert secret not in repr(s) and secret not in str(s)
