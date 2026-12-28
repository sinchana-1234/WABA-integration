"""Service configuration, read from environment variables (or a local .env file).

Values that depend on clinical, business or legal approval have no defaults on
purpose: until they are set, the service records alerts but sends nothing.
"""
import re
from functools import lru_cache

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import URL

from app.services.phone import to_whatsapp_digits

MYSQL_SETTINGS = "MYSQL_HOST, MYSQL_DATABASE, MYSQL_USERNAME, MYSQL_PASSWORD (or GLIXIFY_MYSQL_URL)"


def validate_schema_name(value: str) -> str:
    """The service schema must be a plain dedicated name: never "public" or a system schema."""
    if not re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", value):
        raise ValueError("DATABASE_SCHEMA must be a lowercase name (letters, digits, underscore)")
    if value in ("public", "information_schema") or value.startswith("pg_"):
        raise ValueError(f"DATABASE_SCHEMA={value} is not allowed; use a dedicated schema such as whatsapp_notify")
    return value


def _csv(value: str) -> list[str]:
    return [item.strip() for item in value.split(",") if item.strip()]


def _connection_url(full_url_name: str, full_url: str, driver: str, default_port: int,
                    parts: dict[str, object], required: bool) -> str:
    """The connection URL: either the full URL setting, or one built from the separate settings
    in `parts` (env-var name -> value, in the order host, port, database, user, password).

    Supplying both forms is refused, so it is never unclear which database is used. Errors name
    settings only, never their values. URL.create escapes the password, so characters such as
    @ : / # $ ! ( ) * need no manual encoding."""
    given = [name for name, value in parts.items() if value not in (None, "")]
    if full_url:
        if given:
            raise ValueError(f"Set either {full_url_name} or the separate settings, not both "
                             f"(also set: {', '.join(given)})")
        return full_url
    needed = [name for name in parts if not name.endswith("_PORT")]  # the port has a default
    if not given:
        if required:
            raise ValueError(f"Database connection not configured: set {', '.join(needed)} "
                             f"(or {full_url_name})")
        return ""
    if missing := [name for name in needed if parts[name] in (None, "")]:
        raise ValueError(f"Database connection incomplete: missing {', '.join(missing)}")
    host, port, database, username, password = parts.values()
    return URL.create(driver, username=username, password=password.get_secret_value(), host=host,
                      port=port or default_port, database=database).render_as_string(hide_password=False)


class Settings(BaseSettings):
    # An empty value (e.g. ALERT_MAX_AGE_MINUTES= in .env) means "not set": optional settings
    # stay unset and required ones (the PostgreSQL connection, PHONE_HASH_KEY) fail at start-up.
    # hide_input_in_errors: a configuration error never prints values (passwords, URLs, tokens).
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", env_ignore_empty=True,
                                      hide_input_in_errors=True)

    # --- PostgreSQL holding the service's own tables (read-write, own schema only) ---
    # Set EITHER the DB_* settings (Glixify's convention) OR DATABASE_URL, never both.
    # database_url is always the final URL used by the application, workers and migrations.
    database_url: str = Field(default="", repr=False)
    db_host: str = ""
    db_port: int | None = Field(default=None, ge=1, le=65535)   # default 5432
    db_name: str = ""
    db_user: str = ""
    db_password: SecretStr | None = None
    # Every service table lives in this schema; the service never uses "public", so it cannot
    # collide with tables (or an alembic_version table) of the database it shares.
    database_schema: str = "whatsapp_notify"

    # --- Glixify MySQL, accessed with a read-only user ---
    # Set EITHER the MYSQL_* settings OR GLIXIFY_MYSQL_URL, never both. Optional at start-up:
    # alert intake and the worker report it as missing until it is set.
    glixify_mysql_url: str = Field(default="", repr=False)
    mysql_host: str = ""
    mysql_port: int | None = Field(default=None, ge=1, le=65535)  # default 3306
    mysql_database: str = ""
    mysql_username: str = ""
    mysql_password: SecretStr | None = None
    glixify_role_patient_id: int = 1
    glixify_role_doctor_id: int = 2
    glixify_role_dha_id: int = 3          # "Health Coach" in Glixify
    glixify_active_user_status: int = 1

    # --- Alert intake: the Glixify backend sends each alert to POST /api/v1/glucose-alerts ---
    alert_api_key: str = ""               # shared secret (Bearer token); empty = endpoint disabled
    alert_clock_skew_seconds: int = 300   # alerts timestamped further in the future are rejected

    # --- Pending clinical / business / legal approval: no defaults ---
    eligible_alert_levels: str = ""       # comma-separated Glixify glucose_level values
    alert_max_age_minutes: int | None = None
    repeat_cooldown_minutes: int | None = None
    whatsapp_consent_type: str = ""       # consent_master.consent_type for WhatsApp
    patient_disclosure_consent_type: str = ""  # patient consent needed before messaging staff

    templates_file: str = "templates.json"
    display_timezone: str = "Asia/Kolkata"  # used only to format times inside templates

    # --- Meta WhatsApp Cloud API ---
    meta_graph_api_version: str = ""
    whatsapp_access_token: str = ""
    whatsapp_phone_number_id: str = ""
    whatsapp_business_account_id: str = ""
    meta_app_secret: str = ""
    whatsapp_webhook_verify_token: str = ""
    whatsapp_sending_enabled: bool = False
    whatsapp_http_timeout_seconds: float = 10.0
    whatsapp_max_sends_per_second: float = 20.0
    # QA safety: while true (the default), only numbers in WHATSAPP_TEST_RECIPIENTS can receive
    # messages; an empty list means nobody. Set to false only for approved production use.
    whatsapp_restrict_to_test_recipients: bool = True
    whatsapp_test_recipients: str = ""   # comma-separated, international format, e.g. +919800000100

    # --- Notification worker ---
    worker_batch_size: int = 20
    worker_idle_seconds: float = 2.0
    job_lease_seconds: int = 120
    max_send_attempts: int = 5
    retry_base_seconds: int = 10
    retry_max_seconds: int = 600
    auth_failure_pause_seconds: int = 300
    unknown_review_minutes: int = 30

    # --- Privacy and operations ---
    phone_hash_key: str                   # secret used to store opted-out numbers as hashes
    opt_out_keywords: str = "STOP,UNSUBSCRIBE"
    ops_api_key: str = ""                 # empty = operations endpoint disabled

    @field_validator("database_schema")
    @classmethod
    def _check_schema(cls, value: str) -> str:
        return validate_schema_name(value)

    @model_validator(mode="after")
    def _build_connection_urls(self) -> "Settings":
        self.database_url = _connection_url(
            "DATABASE_URL", self.database_url, "postgresql+psycopg", 5432,
            {"DB_HOST": self.db_host, "DB_PORT": self.db_port, "DB_NAME": self.db_name,
             "DB_USER": self.db_user, "DB_PASSWORD": self.db_password}, required=True)
        self.glixify_mysql_url = _connection_url(
            "GLIXIFY_MYSQL_URL", self.glixify_mysql_url, "mysql+pymysql", 3306,
            {"MYSQL_HOST": self.mysql_host, "MYSQL_PORT": self.mysql_port,
             "MYSQL_DATABASE": self.mysql_database, "MYSQL_USERNAME": self.mysql_username,
             "MYSQL_PASSWORD": self.mysql_password}, required=False)
        return self

    @field_validator("alert_api_key", "meta_graph_api_version", "whatsapp_access_token",
                     "whatsapp_phone_number_id", "whatsapp_business_account_id", "meta_app_secret",
                     "whatsapp_webhook_verify_token")
    @classmethod
    def _strip_credential(cls, value: str) -> str:
        # Pasted tokens and IDs often carry a trailing space or newline. In a header, the HTTP
        # layer refuses them before anything is sent; in the URL they break the request.
        return value.strip()

    @property
    def eligible_levels(self) -> set[str]:
        return set(_csv(self.eligible_alert_levels))

    @property
    def test_recipient_digits(self) -> set[str]:
        """Allowlisted numbers in WhatsApp format. An invalid entry stops start-up."""
        digits = set()
        for raw in _csv(self.whatsapp_test_recipients):
            normalised = to_whatsapp_digits(raw)
            if normalised is None:
                raise ValueError(f"WHATSAPP_TEST_RECIPIENTS has an invalid number: {raw[:4]}…")
            digits.add(normalised)
        return digits

    @property
    def opt_out_words(self) -> set[str]:
        return {word.upper() for word in _csv(self.opt_out_keywords)}

    def missing_alert_settings(self) -> list[str]:
        """Settings alert processing cannot run without."""
        missing = []
        if not self.glixify_mysql_url:
            missing.append(MYSQL_SETTINGS)
        if not self.eligible_levels:
            missing.append("ELIGIBLE_ALERT_LEVELS")
        if self.alert_max_age_minutes is None:
            missing.append("ALERT_MAX_AGE_MINUTES")
        if self.repeat_cooldown_minutes is None:
            missing.append("REPEAT_COOLDOWN_MINUTES")
        return missing

    def missing_intake_settings(self) -> list[str]:
        """Settings POST /api/v1/glucose-alerts cannot work without."""
        return ([] if self.alert_api_key else ["ALERT_API_KEY"]) + self.missing_alert_settings()

    def missing_sending_settings(self) -> list[str]:
        """Settings real sending cannot run without (checked only when sending is enabled)."""
        required = {
            "META_GRAPH_API_VERSION": self.meta_graph_api_version,
            "WHATSAPP_ACCESS_TOKEN": self.whatsapp_access_token,
            "WHATSAPP_PHONE_NUMBER_ID": self.whatsapp_phone_number_id,
            "WHATSAPP_CONSENT_TYPE": self.whatsapp_consent_type,
            "PATIENT_DISCLOSURE_CONSENT_TYPE": self.patient_disclosure_consent_type,
        }
        return [name for name, value in required.items() if not value]

    def missing_webhook_settings(self) -> list[str]:
        required = {
            "META_APP_SECRET": self.meta_app_secret,
            "WHATSAPP_WEBHOOK_VERIFY_TOKEN": self.whatsapp_webhook_verify_token,
            "WHATSAPP_PHONE_NUMBER_ID": self.whatsapp_phone_number_id,
            "WHATSAPP_BUSINESS_ACCOUNT_ID": self.whatsapp_business_account_id,
        }
        return [name for name, value in required.items() if not value]


@lru_cache
def get_settings() -> Settings:
    return Settings()
