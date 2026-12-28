"""Who receives an alert, and whether each person may receive it right now.

The same check runs when a job is created and again just before it is sent or
retried, so changes to assignments, status, consent or opt-outs in between are honoured.
"""
from dataclasses import dataclass

from sqlalchemy.orm import Session

from app.config import Settings
from app.domain import Role, SkipReason
from app.integrations.glixify_directory import ConsentRecord, Directory
from app.models import OptOut
from app.services.phone import phone_hash, to_whatsapp_digits


@dataclass(frozen=True)
class Candidate:
    role: Role
    user_id: int | None
    missing_reason: SkipReason | None = None   # set when no one holds this role


@dataclass(frozen=True)
class RecipientCheck:
    skip_reason: SkipReason | None
    phone_digits: str | None = None            # used for sending only; never stored
    consent_reference: str | None = None
    disclosure_reference: str | None = None

    @property
    def ok(self) -> bool:
        return self.skip_reason is None


def _consent_problem(record: ConsentRecord | None, missing: SkipReason, withdrawn: SkipReason):
    if record is None or not record.accepted:
        return missing
    if record.withdrawn_at is not None:
        return withdrawn
    return None


class RecipientService:
    def __init__(self, directory: Directory, settings: Settings):
        self._dir = directory
        self._s = settings
        self._test_recipients = settings.test_recipient_digits  # validated once, at start-up
        self._role_ids = {
            Role.PATIENT: settings.glixify_role_patient_id,
            Role.DOCTOR: settings.glixify_role_doctor_id,
            Role.DHA: settings.glixify_role_dha_id,
        }

    def candidates(self, patient_id: int) -> list[Candidate]:
        """Patient, plus every current doctor and DHA (or a record that the role is empty)."""
        team = self._dir.current_care_team(patient_id)
        result = [Candidate(Role.PATIENT, patient_id)]
        for role, missing in ((Role.DOCTOR, SkipReason.NO_CURRENT_DOCTOR), (Role.DHA, SkipReason.NO_CURRENT_DHA)):
            members = [p.user_id for p in team if p.role_id == self._role_ids[role]]
            result += [Candidate(role, uid) for uid in members] or [Candidate(role, None, missing)]
        return result

    def patient_name(self, patient_id: int) -> str | None:
        """The patient's name as stored in Glixify, for templates that include it. Used only to
        fill the message; never stored. Doctor and DHA messages still need the patient's
        disclosure consent (checked in check())."""
        person = self._dir.get_person(patient_id)
        return person.display_name if person else None

    def check(self, session: Session, patient_id: int, user_id: int, role: Role) -> RecipientCheck:
        person = self._dir.get_person(user_id)
        if person is None:
            return RecipientCheck(SkipReason.USER_NOT_FOUND)
        if person.role_id != self._role_ids[role]:
            return RecipientCheck(SkipReason.WRONG_ROLE)
        if person.status != self._s.glixify_active_user_status:
            return RecipientCheck(SkipReason.INACTIVE_USER)
        if role is not Role.PATIENT and not self._dir.is_current_care_team(patient_id, user_id):
            return RecipientCheck(SkipReason.NOT_CURRENT_CARE_TEAM)

        digits = to_whatsapp_digits(person.mobile_number)
        if digits is None:
            return RecipientCheck(SkipReason.INVALID_PHONE)
        if self._s.whatsapp_restrict_to_test_recipients and digits not in self._test_recipients:
            return RecipientCheck(SkipReason.NOT_A_TEST_RECIPIENT)
        if self._dir.active_users_with_number(person.mobile_number) > 1:
            return RecipientCheck(SkipReason.SHARED_PHONE)
        if session.get(OptOut, phone_hash(digits, self._s.phone_hash_key)) is not None:
            return RecipientCheck(SkipReason.OPTED_OUT)

        if not self._s.whatsapp_consent_type:
            return RecipientCheck(SkipReason.CONSENT_NOT_CONFIGURED)
        consent = self._dir.get_consent(user_id, self._s.whatsapp_consent_type)
        problem = _consent_problem(consent, SkipReason.NO_CONSENT, SkipReason.CONSENT_WITHDRAWN)
        if problem:
            return RecipientCheck(problem)

        disclosure_ref = None
        if role is not Role.PATIENT:
            if not self._s.patient_disclosure_consent_type:
                return RecipientCheck(SkipReason.DISCLOSURE_NOT_CONFIGURED)
            disclosure = self._dir.get_consent(patient_id, self._s.patient_disclosure_consent_type)
            if _consent_problem(disclosure, SkipReason.NO_DISCLOSURE_AUTHORIZATION,
                                SkipReason.NO_DISCLOSURE_AUTHORIZATION):
                return RecipientCheck(SkipReason.NO_DISCLOSURE_AUTHORIZATION)
            disclosure_ref = f"consent_master:{disclosure.consent_id}"

        return RecipientCheck(None, digits, f"consent_master:{consent.consent_id}", disclosure_ref)
