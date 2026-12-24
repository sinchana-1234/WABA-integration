"""Read-only lookups of Glixify users for campaigns (MySQL tables users and consent_master).

Health data (readings, plans, conditions) is deliberately not available as a filter:
selecting people by it needs legal approval.
"""
import re
from dataclasses import dataclass
from datetime import date, timedelta

from sqlalchemy import Engine, bindparam, text

from app.config import Settings

_CHUNK = 500


@dataclass(frozen=True)
class UserFilter:
    search: str = ""                    # part of a name, a user ID, or the end of a phone number
    city: str = ""
    state: str = ""
    with_consent: bool = False          # only people who accepted offers and have not withdrawn
    registered_from: date | None = None
    registered_to: date | None = None   # inclusive


@dataclass(frozen=True)
class ListedUser:
    user_id: int
    name: str
    city: str
    state: str


@dataclass(frozen=True)
class MarketingFacts:
    """What decides whether one person may receive an offer."""
    user_id: int
    role_id: int
    status: int
    mobile_number: str | None
    active_users_with_number: int
    consent_id: int | None
    consent_accepted: bool
    consent_withdrawn: bool


def _storable(value: str) -> str:
    """The users table (utf8mb3) cannot hold emoji, and MySQL refuses to compare them with it.
    They can never match, so they are replaced with a character that is never in a name."""
    return re.sub(r"[^\u0000-\uffff]", "\ufffd", value).strip()


def _like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class UserDirectory:
    def __init__(self, engine: Engine, settings: Settings):
        self._engine = engine
        self._patient = settings.glixify_role_patient_id
        self._active = settings.glixify_active_user_status
        self._consent_type = settings.marketing_consent_type

    def _where(self, f: UserFilter) -> tuple[str, dict]:
        """Active patients only, narrowed by the filter. Values are always bound parameters."""
        parts, params = ["u.role_id = :role", "u.status = :active"], {"role": self._patient, "active": self._active}
        if search := " ".join(_storable(f.search).split()):
            options = ["CONCAT_WS(' ', TRIM(u.first_name), TRIM(u.last_name)) LIKE :name"]
            params["name"] = f"%{_like(search)}%"
            digits = search.lstrip("+")
            if digits.isascii() and digits.isdigit():
                if len(digits) <= 9:
                    options.append("u.id = :uid")
                    params["uid"] = int(digits)
                if len(digits) >= 4:
                    options.append("u.mobile_number LIKE :phone")
                    params["phone"] = f"%{digits}"
            parts.append(f"({' OR '.join(options)})")
        for column in ("city", "state"):
            if value := _storable(getattr(f, column)):
                parts.append(f"TRIM(u.{column}) = :{column}")
                params[column] = value
        if f.registered_from:
            parts.append("u.created >= :from_date")
            params["from_date"] = f.registered_from
        if f.registered_to:
            parts.append("u.created < :to_date")
            params["to_date"] = f.registered_to + timedelta(days=1)
        if f.with_consent:
            parts.append("EXISTS (SELECT 1 FROM consent_master c WHERE c.user_id = u.id "
                         "AND c.consent_type = :ctype AND c.accepted = 1 AND c.withdrawn_at IS NULL)")
            params["ctype"] = self._consent_type
        return " AND ".join(parts), params

    def count(self, f: UserFilter) -> int:
        where, params = self._where(f)
        with self._engine.connect() as conn:
            return conn.execute(text(f"SELECT COUNT(*) FROM users u WHERE {where}"), params).scalar_one()

    def page(self, f: UserFilter, limit: int, offset: int) -> list[ListedUser]:
        where, params = self._where(f)
        sql = text(f"SELECT u.id, u.first_name, u.last_name, u.city, u.state FROM users u WHERE {where} "
                   "ORDER BY u.id LIMIT :limit OFFSET :offset")
        with self._engine.connect() as conn:
            rows = conn.execute(sql, {**params, "limit": limit, "offset": offset}).all()
        return [ListedUser(r.id, " ".join(f"{r.first_name or ''} {r.last_name or ''}".split()),
                           (r.city or "").strip(), (r.state or "").strip()) for r in rows]

    def matching_ids(self, f: UserFilter, limit: int) -> list[int]:
        where, params = self._where(f)
        sql = text(f"SELECT u.id FROM users u WHERE {where} ORDER BY u.id LIMIT :limit")
        with self._engine.connect() as conn:
            return list(conn.execute(sql, {**params, "limit": limit}).scalars())

    def marketing_facts(self, user_ids: list[int]) -> dict[int, MarketingFacts]:
        """Current status, number and offer consent. Unknown IDs are simply absent."""
        sql = text(
            "SELECT u.id, u.role_id, u.status, u.mobile_number, "
            "(SELECT COUNT(*) FROM users x WHERE x.mobile_number = u.mobile_number AND x.status = :active) AS same, "
            "c.id AS consent_id, c.accepted, c.withdrawn_at "
            "FROM users u LEFT JOIN consent_master c ON c.user_id = u.id AND c.consent_type = :ctype "
            "WHERE u.id IN :ids ORDER BY u.id, c.id"
        ).bindparams(bindparam("ids", expanding=True))
        facts = {}
        with self._engine.connect() as conn:
            for start in range(0, len(user_ids), _CHUNK):
                for r in conn.execute(sql, {"active": self._active, "ctype": self._consent_type,
                                            "ids": user_ids[start:start + _CHUNK]}):
                    # Should there ever be several consent rows, the newest (highest id) wins.
                    facts[r.id] = MarketingFacts(r.id, r.role_id, r.status, r.mobile_number, r.same,
                                                 r.consent_id, bool(r.accepted), r.withdrawn_at is not None)
        return facts