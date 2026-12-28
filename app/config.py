"""Service configuration, read from environment variables (or a local .env file).

Values that depend on clinical, business or legal approval have no defaults on
purpose: until they are set, the service records alerts but sends nothing.
"""
import re
from dataclasses import dataclass
from functools import lru_cache

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.services.phone import to_whatsapp_digits


def validate_schema_name(value: str) -> str:
    """The service schema must be a plain dedicated name: never "public" or a system schema."""
    if not re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", value):
        raise ValueError("DATABASE_SCHEMA must be a lowercase name (letters, digits, underscore)")
    if value in ("public", "information_schema") or value.startswith("pg_"):
        raise ValueError(f"DATABASE_SCHEMA={value} is not allowed; use a dedicated schema such as whatsapp_notify")
    return value


def _csv(value: str) -> list[str]:
    return [item.strip() for item in value.split(",") if item.strip()]


@dataclass(frozen=True)
class CampaignOperator:
    """A person allowed to use the campaign API, identified by their own key."""
    user_id: int
    role: str      # CREATOR or APPROVER
    key: str


class Settings(BaseSettings):
    # An empty value (e.g. ALERT_MAX_AGE_MINUTES= in .env) means "not set": optional settings
    # stay unset and required ones (DATABASE_URL, PHONE_HASH_KEY) fail at start-up.
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", env_ignore_empty=True)

    # --- PostgreSQL holding the service's own tables (read-write, own schema only) ---
    database_url: str
    # Every service table lives in this schema; the service never uses "public", so it cannot
    # collide with tables (or an alembic_version table) of the database it shares.
    database_schema: str = "whatsapp_notify"

    # --- Glixify MySQL, accessed with a read-only user ---
    glixify_mysql_url: str = ""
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

    # --- Marketing campaigns (never affect alert sending) ---
    # Who may use the campaign API: comma-separated "<Glixify admin id>:<CREATOR|APPROVER>:<key>".
    # Empty = the campaign API answers 503 (disabled).
    campaign_operators: str = ""
    marketing_consent_type: str = ""      # consent_master.consent_type for offers; no default
    campaign_stop_button_text: str = "Stop offers"   # quick-reply button every campaign template must have
    campaign_templates_file: str = "campaign_templates.json"   # used only without Meta credentials
    campaign_phone_number_id: str = ""    # empty = the same number as alerts
    campaign_max_sends_per_second: float = 5.0
    campaign_expiry_hours: int = 24       # unsent messages are dropped this long after the start
    campaign_max_recipients: int = 1000
    campaign_min_days_between_offers: int = 0   # 0 = no limit per person
    marketing_opt_out_keywords: str = "STOP OFFERS"   # typed replies that stop offers only

    # --- Privacy and operations ---
    phone_hash_key: str                   # secret used to store opted-out numbers as hashes
    opt_out_keywords: str = "STOP,UNSUBSCRIBE"
    ops_api_key: str = ""                 # empty = operations endpoint disabled

    @field_validator("database_schema")
    @classmethod
    def _check_schema(cls, value: str) -> str:
        return validate_schema_name(value)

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

    @property
    def marketing_opt_out_words(self) -> set[str]:
        return {word.upper() for word in _csv(self.marketing_opt_out_keywords)}

    @property
    def can_read_meta_templates(self) -> bool:
        return bool(self.meta_graph_api_version and self.whatsapp_access_token and self.whatsapp_business_account_id)

    @property
    def campaign_sender_id(self) -> str:
        return self.campaign_phone_number_id or self.whatsapp_phone_number_id

    @property
    def own_phone_number_ids(self) -> set[str]:
        """Our WhatsApp numbers: webhooks for any other number are ignored."""
        return {i for i in (self.whatsapp_phone_number_id, self.campaign_phone_number_id) if i}

    def operators(self) -> list[CampaignOperator]:
        """Parsed CAMPAIGN_OPERATORS. Raises ValueError (never showing a key) if badly written."""
        result = []
        for number, entry in enumerate(_csv(self.campaign_operators), start=1):
            parts = entry.split(":", 2)
            if len(parts) != 3 or not parts[0].isdigit() or parts[1] not in ("CREATOR", "APPROVER"):
                raise ValueError(f"CAMPAIGN_OPERATORS entry {number} must be <id>:<CREATOR|APPROVER>:<key>")
            if len(parts[2]) < 24:
                raise ValueError(f"CAMPAIGN_OPERATORS entry {number}: the key must have 24 or more characters")
            result.append(CampaignOperator(int(parts[0]), parts[1], parts[2]))
        if len({o.user_id for o in result}) != len(result) or len({o.key for o in result}) != len(result):
            raise ValueError("CAMPAIGN_OPERATORS: every person needs their own id and their own key")
        return result

    def missing_campaign_sending_settings(self) -> list[str]:
        """Settings real campaign sending cannot run without (checked only when sending is enabled)."""
        required = {
            "META_GRAPH_API_VERSION": self.meta_graph_api_version,
            "WHATSAPP_ACCESS_TOKEN": self.whatsapp_access_token,
            "CAMPAIGN_PHONE_NUMBER_ID or WHATSAPP_PHONE_NUMBER_ID": self.campaign_sender_id,
            "MARKETING_CONSENT_TYPE": self.marketing_consent_type,
        }
        return [name for name, value in required.items() if not value]

    def missing_alert_settings(self) -> list[str]:
        """Settings alert processing cannot run without."""
        missing = []
        if not self.glixify_mysql_url:
            missing.append("GLIXIFY_MYSQL_URL")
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