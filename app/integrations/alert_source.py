"""The contract every alert-source adapter (Glixify MySQL or Glixify Alerts API) fulfils.

Nothing outside an adapter knows where alerts come from. Adapters may return the
same alert more than once (overlapping reads); the processor ignores repeats.
They must never return an alert at or before `baseline`, the high-water mark
recorded on first start, so re-checking recent alerts cannot reach history.
"""
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from app.config import Settings


@dataclass(frozen=True)
class SourceAlert:
    source_alert_id: str
    patient_id: int
    glucose_level: str | None
    alert_created_at: datetime            # timezone-aware, UTC
    glucose_value: float | None = None
    recorded_doctor_id: int | None = None  # kept for audit only
    recorded_dha_id: int | None = None


@dataclass(frozen=True)
class AlertPage:
    alerts: list[SourceAlert]
    next_cursor: str
    has_more: bool


class AlertSource(Protocol):
    name: str

    def high_water_mark(self) -> str:
        """Cursor of the newest existing alert. Used once, so history is never sent."""
        ...

    def fetch_after(self, cursor: str, baseline: str, limit: int) -> AlertPage:
        """Alerts after the cursor (never at or before `baseline`), oldest first,
        plus the cursor to continue from."""
        ...


def build_alert_source(settings: Settings) -> AlertSource:
    """Return the configured adapter.

    The MySQL (`clinical_alert`) and Alerts API adapters are added once the Glixify
    development team confirms which source to use; see the implementation plan.
    """
    raise RuntimeError(
        f"ALERT_SOURCE={settings.alert_source!r} has no adapter yet. "
        "The alert-source adapter is built after the Alerts API review."
    )
