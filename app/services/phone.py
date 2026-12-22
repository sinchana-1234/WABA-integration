"""Phone number handling. Glixify stores numbers as '+<country code><number>'."""
import hashlib
import hmac
import re

_E164 = re.compile(r"^\+[1-9]\d{7,14}$")
_SEPARATORS = re.compile(r"[\s\-()]")


def to_whatsapp_digits(raw: str | None) -> str | None:
    """Return the number as WhatsApp expects it (digits only, with country code),
    or None if it is not a complete international number."""
    if not raw:
        return None
    cleaned = _SEPARATORS.sub("", raw)
    if not _E164.match(cleaned):
        return None
    return cleaned[1:]


def last4(digits: str) -> str:
    return digits[-4:]


def phone_hash(digits: str, key: str) -> str:
    """Keyed hash, so opted-out numbers can be matched without being stored."""
    return hmac.new(key.encode(), digits.encode(), hashlib.sha256).hexdigest()
