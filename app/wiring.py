"""Builds the services from configuration. Tests replace these with their own instances."""
from functools import lru_cache

from app.config import get_settings
from app.database import glixify_engine, session_factory
from app.integrations.glixify_directory import GlixifyDirectory
from app.integrations.meta_templates import MetaTemplates
from app.integrations.user_directory import UserDirectory
from app.integrations.whatsapp_client import WhatsAppClient
from app.services.alert_processor import AlertProcessor
from app.services.campaign_sender import CampaignSender
from app.services.campaign_service import CampaignService
from app.services.campaign_templates import CampaignTemplates
from app.services.marketing_eligibility import MarketingEligibility
from app.services.notification_sender import NotificationSender
from app.services.recipient_service import RecipientService
from app.services.status_service import StatusService
from app.services.template_service import TemplateService


@lru_cache
def recipient_service() -> RecipientService:
    settings = get_settings()
    return RecipientService(GlixifyDirectory(glixify_engine(), settings), settings)


@lru_cache
def template_service() -> TemplateService:
    settings = get_settings()
    return TemplateService.from_file(settings.templates_file, settings.display_timezone)


def alert_processor() -> AlertProcessor:
    return AlertProcessor(session_factory(), recipient_service(), template_service(), get_settings())


def notification_sender() -> NotificationSender:
    settings = get_settings()
    client = WhatsAppClient(settings) if settings.whatsapp_sending_enabled else None
    return NotificationSender(session_factory(), recipient_service(), template_service(), client, settings)


@lru_cache
def status_service() -> StatusService:
    return StatusService(session_factory(), get_settings())


@lru_cache
def campaign_templates() -> CampaignTemplates | MetaTemplates:
    settings = get_settings()
    if settings.can_read_meta_templates:
        return MetaTemplates(settings)
    return CampaignTemplates.from_file(settings.campaign_templates_file)


@lru_cache
def campaign_service() -> CampaignService:
    settings = get_settings()
    if not settings.glixify_mysql_url:
        raise ValueError("GLIXIFY_MYSQL_URL is not set")
    users = UserDirectory(glixify_engine(), settings)
    client = WhatsAppClient(settings) if settings.whatsapp_sending_enabled else None  # test sends only
    return CampaignService(session_factory(), users, MarketingEligibility(users, settings),
                           campaign_templates(), client, settings)


def campaign_sender() -> CampaignSender:
    settings = get_settings()
    client = WhatsAppClient(settings) if settings.whatsapp_sending_enabled else None
    return CampaignSender(session_factory(), campaign_service(), client, settings)