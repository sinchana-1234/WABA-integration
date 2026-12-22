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
