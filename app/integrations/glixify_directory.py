"""Read-only lookups of people, care teams and consent in Glixify MySQL.

Table and column names were verified on the Glixify QA database (Phase 1).
Assignment windows use MySQL NOW() so they are judged in the same time zone
Glixify stores them in.
"""
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from sqlalchemy import Engine, text

from app.config import Settings


@dataclass(frozen=True)
class Person:
    user_id: int
    role_id: int
    status: int
    mobile_number: str | None
    first_name: str | None = None   # read only by get_person (users.first_name / last_name)
    last_name: str | None = None

    @property
    def display_name(self) -> str | None:
        """First and last name as stored, or None if neither is set."""
        parts = [p.strip() for p in (self.first_name, self.last_name) if p and p.strip()]
        return " ".join(parts) or None


@dataclass(frozen=True)
class ConsentRecord:
    consent_id: int
    accepted: bool
    accepted_at: datetime | None
    withdrawn_at: datetime | None


class Directory(Protocol):
    def get_person(self, user_id: int) -> Person | None: ...
    def current_care_team(self, patient_id: int) -> list[Person]: ...
    def is_current_care_team(self, patient_id: int, staff_user_id: int) -> bool: ...
    def active_users_with_number(self, mobile_number: str) -> int: ...
    def get_consent(self, user_id: int, consent_type: str) -> ConsentRecord | None: ...


_CURRENT = ("(m.from_date IS NULL OR m.from_date <= NOW()) "
            "AND (m.to_date IS NULL OR m.to_date >= NOW())")


class GlixifyDirectory:
    def __init__(self, engine: Engine, settings: Settings):
        self._engine = engine
        self._staff_roles = (settings.glixify_role_doctor_id, settings.glixify_role_dha_id)
        self._active = settings.glixify_active_user_status

    def get_person(self, user_id: int) -> Person | None:
        sql = text("SELECT id, role_id, status, mobile_number, first_name, last_name FROM users WHERE id = :id")
        with self._engine.connect() as conn:
            row = conn.execute(sql, {"id": user_id}).first()
        if row is None:
            return None
        return Person(row.id, row.role_id, row.status, row.mobile_number, row.first_name, row.last_name)

    def current_care_team(self, patient_id: int) -> list[Person]:
        sql = text(
            "SELECT u.id, u.role_id, u.status, u.mobile_number "
            "FROM patients_doctors_mapping m JOIN users u ON u.id = m.user_id "
            f"WHERE m.patient_id = :pid AND u.role_id IN (:doctor, :dha) AND {_CURRENT} "
            "ORDER BY u.role_id, u.id"
        )
        params = {"pid": patient_id, "doctor": self._staff_roles[0], "dha": self._staff_roles[1]}
        with self._engine.connect() as conn:
            rows = conn.execute(sql, params).all()
        return [Person(r.id, r.role_id, r.status, r.mobile_number) for r in rows]

    def is_current_care_team(self, patient_id: int, staff_user_id: int) -> bool:
        sql = text(
            "SELECT 1 FROM patients_doctors_mapping m "
            f"WHERE m.patient_id = :pid AND m.user_id = :uid AND {_CURRENT} LIMIT 1"
        )
        with self._engine.connect() as conn:
            return conn.execute(sql, {"pid": patient_id, "uid": staff_user_id}).first() is not None

    def active_users_with_number(self, mobile_number: str) -> int:
        sql = text("SELECT COUNT(*) FROM users WHERE mobile_number = :m AND status = :active")
        with self._engine.connect() as conn:
            return conn.execute(sql, {"m": mobile_number, "active": self._active}).scalar_one()

    def get_consent(self, user_id: int, consent_type: str) -> ConsentRecord | None:
        sql = text(
            "SELECT id, accepted, accepted_at, withdrawn_at FROM consent_master "
            "WHERE user_id = :uid AND consent_type = :ctype ORDER BY id DESC LIMIT 1"
        )
        with self._engine.connect() as conn:
            row = conn.execute(sql, {"uid": user_id, "ctype": consent_type}).first()
        if row is None:
            return None
        return ConsentRecord(row.id, bool(row.accepted), row.accepted_at, row.withdrawn_at)
