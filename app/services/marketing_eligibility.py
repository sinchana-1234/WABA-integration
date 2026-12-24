"""Whether a person may receive an offer right now.

The same check runs for the user list, when a campaign starts, and again just before each
message is sent, so changes to status, consent or opt-outs in between are honoured.
"""
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings
from app.domain import SkipReason
from app.integrations.user_directory import MarketingFacts, UserDirectory
from app.models import MarketingOptOut, OptOut
from app.services.phone import phone_hash, to_whatsapp_digits
from app.services.recipient_service import RecipientCheck


class MarketingEligibility:
    def __init__(self, users: UserDirectory, settings: Settings):
        self._users = users
        self._s = settings
        self._test_recipients = settings.test_recipient_digits  # validated once, at start-up

    def check(self, session: Session, user_id: int) -> RecipientCheck:
        return self.check_many(session, [user_id])[user_id]

    def check_many(self, session: Session, user_ids: list[int]) -> dict[int, RecipientCheck]:
        facts = self._users.marketing_facts(user_ids)
        hashes = {}
        for f in facts.values():
            if digits := to_whatsapp_digits(f.mobile_number):
                hashes[f.user_id] = phone_hash(digits, self._s.phone_hash_key)
        wanted = list(hashes.values())
        stopped_all = set(session.scalars(select(OptOut.phone_hash).where(OptOut.phone_hash.in_(wanted))))
        stopped_offers = set(session.scalars(
            select(MarketingOptOut.phone_hash).where(MarketingOptOut.phone_hash.in_(wanted))))
        return {uid: self._decide(facts.get(uid), hashes.get(uid), stopped_all, stopped_offers)
                for uid in user_ids}

    def _decide(self, f: MarketingFacts | None, hashed: str | None,
                stopped_all: set[str], stopped_offers: set[str]) -> RecipientCheck:
        if f is None:
            return RecipientCheck(SkipReason.USER_NOT_FOUND)
        if f.role_id != self._s.glixify_role_patient_id:
            return RecipientCheck(SkipReason.WRONG_ROLE)
        digits = to_whatsapp_digits(f.mobile_number)

        def skip(reason: SkipReason) -> RecipientCheck:
            return RecipientCheck(reason, digits)

        if f.status != self._s.glixify_active_user_status:
            return skip(SkipReason.INACTIVE_USER)
        if digits is None:
            return skip(SkipReason.INVALID_PHONE)
        if f.active_users_with_number > 1:
            return skip(SkipReason.SHARED_PHONE)
        if hashed in stopped_all:
            return skip(SkipReason.OPTED_OUT)
        if hashed in stopped_offers:
            return skip(SkipReason.OFFERS_OPTED_OUT)
        if not self._s.marketing_consent_type:
            return skip(SkipReason.CONSENT_NOT_CONFIGURED)
        if f.consent_id is None or (not f.consent_accepted and not f.consent_withdrawn):
            return skip(SkipReason.NO_CONSENT)
        if f.consent_withdrawn:
            return skip(SkipReason.CONSENT_WITHDRAWN)
        if self._s.whatsapp_restrict_to_test_recipients and digits not in self._test_recipients:
            return skip(SkipReason.NOT_A_TEST_RECIPIENT)
        return RecipientCheck(None, digits, f"consent_master:{f.consent_id}")