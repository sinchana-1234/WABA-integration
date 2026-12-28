"""The glucose alert as received from the Glixify backend (see app/api/alerts.py).

Glixify detects and classifies alerts; this service never recalculates them.
"""
from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True)
class SourceAlert:
    source_alert_id: str
    patient_id: int
    glucose_level: str | None
    alert_created_at: datetime            # timezone-aware
    glucose_value: float | None = None
    recorded_doctor_id: int | None = None  # kept for audit only
    recorded_dha_id: int | None = None
    alert_threshold: float | None = None   # mg/dL, as configured in Glixify (sent by the backend)
    patient_name: str | None = None        # looked up in Glixify when needed; never stored
