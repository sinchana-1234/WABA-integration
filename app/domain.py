"""Shared vocabulary: notification states, skip reasons, roles."""
from enum import StrEnum


class Role(StrEnum):
    PATIENT = "PATIENT"
    DOCTOR = "DOCTOR"
    DHA = "DHA"


class AlertDecision(StrEnum):
    ELIGIBLE = "ELIGIBLE"
    LEVEL_NOT_ELIGIBLE = "LEVEL_NOT_ELIGIBLE"
    LEVEL_MISSING = "LEVEL_MISSING"
    EXPIRED = "EXPIRED"


class IntakeOutcome(StrEnum):
    """What happened to one alert submitted by the Glixify backend."""
    ACCEPTED = "accepted"      # stored for the first time
    DUPLICATE = "duplicate"    # same alert ID already stored with identical details
    CONFLICT = "conflict"      # same alert ID already stored with different details; rejected


class Status(StrEnum):
    PENDING = "PENDING"          # job created, waiting (or waiting to retry)
    IN_PROGRESS = "IN_PROGRESS"  # claimed by a worker, checks running
    SUBMITTING = "SUBMITTING"    # saved just before calling Meta
    UNKNOWN = "UNKNOWN"          # Meta called, no answer received
    ACCEPTED = "ACCEPTED"        # Meta returned a message id (not proof of delivery)
    SENT = "SENT"
    DELIVERED = "DELIVERED"
    READ = "READ"                # shown in WhatsApp; never a clinical acknowledgement
    FAILED = "FAILED"
    SKIPPED = "SKIPPED"
    EXPIRED = "EXPIRED"
    DRY_RUN = "DRY_RUN"          # sending disabled; request recorded only


class SkipReason(StrEnum):
    NO_CURRENT_DOCTOR = "NO_CURRENT_DOCTOR"
    NO_CURRENT_DHA = "NO_CURRENT_DHA"
    USER_NOT_FOUND = "USER_NOT_FOUND"
    WRONG_ROLE = "WRONG_ROLE"
    INACTIVE_USER = "INACTIVE_USER"
    NOT_CURRENT_CARE_TEAM = "NOT_CURRENT_CARE_TEAM"
    INVALID_PHONE = "INVALID_PHONE"
    SHARED_PHONE = "SHARED_PHONE"
    NOT_A_TEST_RECIPIENT = "NOT_A_TEST_RECIPIENT"
    OPTED_OUT = "OPTED_OUT"
    CONSENT_NOT_CONFIGURED = "CONSENT_NOT_CONFIGURED"
    NO_CONSENT = "NO_CONSENT"
    CONSENT_WITHDRAWN = "CONSENT_WITHDRAWN"
    DISCLOSURE_NOT_CONFIGURED = "DISCLOSURE_NOT_CONFIGURED"
    NO_DISCLOSURE_AUTHORIZATION = "NO_DISCLOSURE_AUTHORIZATION"
    TEMPLATE_NOT_CONFIGURED = "TEMPLATE_NOT_CONFIGURED"
    COOLDOWN = "COOLDOWN"
    # Campaigns only
    OFFERS_OPTED_OUT = "OFFERS_OPTED_OUT"      # stopped offers; alerts still allowed
    RECENT_OFFER = "RECENT_OFFER"              # received another offer too recently
    CAMPAIGN_CANCELLED = "CAMPAIGN_CANCELLED"


class CampaignStatus(StrEnum):
    DRAFT = "DRAFT"
    SCHEDULED = "SCHEDULED"
    RUNNING = "RUNNING"
    PAUSED = "PAUSED"
    COMPLETED = "COMPLETED"
    CANCELLED = "CANCELLED"


# States in which a message may already be on its way to, or with, the recipient.
# Used for the repeat cooldown and the duplicate checks.
LIVE_STATUSES = frozenset({
    Status.PENDING, Status.IN_PROGRESS, Status.SUBMITTING, Status.UNKNOWN,
    Status.ACCEPTED, Status.SENT, Status.DELIVERED, Status.READ, Status.DRY_RUN,
})

# Forward-only ranking for statuses reported by Meta.
DELIVERY_RANK = {
    Status.SUBMITTING: 0, Status.UNKNOWN: 0,
    Status.ACCEPTED: 1, Status.SENT: 2, Status.DELIVERED: 3, Status.READ: 4,
}