"""Campaigns: approval, audience, eligibility, worker, delivery statuses, opt-outs and the API."""
import ast
import inspect
import json
import re
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.config import CampaignOperator, get_settings
from app.domain import CampaignStatus, Role, Status
from app.integrations import user_directory
from app.integrations.meta_templates import MetaTemplates
from app.integrations.user_directory import ListedUser, MarketingFacts, UserFilter
from app.integrations.whatsapp_client import SendOutcome, WhatsAppClient
from app.main import app
from app.models import (Campaign, CampaignRecipient, CampaignRecipientEvent, MarketingOptOut, Notification,
                        OptOut, StatusEvent)
from app.services.alert_processor import AlertProcessor
from app.services.campaign_sender import CampaignSender
from app.services.campaign_service import CampaignDraft, CampaignError, CampaignService
from app.services.campaign_templates import (CampaignContentError, CampaignTemplateError, CampaignTemplates,
                                             TemplatesUnavailable)
from app.services.marketing_eligibility import MarketingEligibility
from app.services.recipient_service import RecipientService
from app.services.status_service import StatusService
from app.wiring import campaign_service, status_service
from tests.conftest import PATIENT, alert, make_settings
from tests.test_webhooks import envelope, post, status

CREATOR = CampaignOperator(501, "CREATOR", "creator-key-for-automated-tests")
APPROVER = CampaignOperator(502, "APPROVER", "approver-key-for-automated-tests")
OPERATORS = f"{CREATOR.user_id}:CREATOR:{CREATOR.key},{APPROVER.user_id}:APPROVER:{APPROVER.key}"
TEMPLATE = {"name": "offer", "language": "en", "body_text": "Get {{discount}} off with {{coupon_code}}",
            "body_parameters": ["discount", "coupon_code"], "stop_button_index": 0, "coupon_button_index": 1}


class FakeUsers:
    """Stands in for Glixify MySQL. Users 1 to 5 are active patients who accepted offers."""
    def __init__(self):
        self.facts = {i: self.make(i) for i in range(1, 6)}

    @staticmethod
    def make(i, **changes):
        values = dict(user_id=i, role_id=1, status=1, mobile_number=f"+9198000010{i:02d}", active_users_with_number=1,
                      consent_id=i * 10, consent_accepted=True, consent_withdrawn=False)
        return MarketingFacts(**{**values, **changes})

    def change(self, i, **changes):
        self.facts[i] = self.make(i, **changes)

    def marketing_facts(self, ids):
        return {i: self.facts[i] for i in ids if i in self.facts}

    def matching_ids(self, f, limit):
        return sorted(self.facts)[:limit]

    def count(self, f):
        return len(self.facts)

    def page(self, f, limit, offset):
        return [ListedUser(i, f"User {i}", "City", "State") for i in sorted(self.facts)[offset:offset + limit]]


class FakeClient:
    def __init__(self, *outcomes, during=None):
        self.outcomes, self.calls, self.during = list(outcomes), [], during

    def send_template(self, to, name, language, components, correlation_id, sender_id=None):
        self.calls.append(dict(to=to, name=name, components=components, id=correlation_id, sender=sender_id))
        if self.during:
            self.during()
        if self.outcomes:
            return self.outcomes.pop(0)
        return SendOutcome("accepted", wamid=f"wamid.c{len(self.calls)}", message_status="accepted")


class World:
    """Everything one campaign test needs, sharing one clock and database."""
    def __init__(self, sessions, clock, **overrides):
        values = dict(whatsapp_sending_enabled=True, marketing_consent_type="WHATSAPP_MARKETING",
                      campaign_operators=OPERATORS, campaign_max_sends_per_second=1000)
        self.settings = make_settings(**{**values, **overrides})
        self.sessions, self.clock, self.users, self.client = sessions, clock, FakeUsers(), FakeClient()
        self.templates = CampaignTemplates.from_dict({"templates": [TEMPLATE]})
        self.build()

    def build(self):
        self.service = CampaignService(self.sessions, self.users, MarketingEligibility(self.users, self.settings),
                                       self.templates, self.client, self.settings, self.clock)
        self.worker = CampaignSender(self.sessions, self.service, self.client, self.settings, self.clock,
                                     sleep=lambda _: None)
        self.webhook = StatusService(self.sessions, self.settings, self.clock)

    def draft(self, **changes):
        values = dict(name="Diwali", template_name="offer", template_language="en", coupon_code="SAVE20",
                      template_parameters={"discount": "20%"}, header_media_url=None, user_ids=[1, 2, 3], user_filter=None)
        return CampaignDraft(**{**values, **changes})

    def approved(self, **changes):
        c = self.service.create(self.draft(**changes), CREATOR)
        self.service.approve(c["id"], c["updated_at"], APPROVER)
        return c["id"]

    def started(self, **changes):
        cid = self.approved(**changes)
        self.service.start(cid, CREATOR)
        return cid

    def jobs(self, cid):
        with self.sessions() as s:
            return {j.user_id: j for j in s.scalars(select(CampaignRecipient).where(CampaignRecipient.campaign_id == cid))}

    def status(self, cid):
        with self.sessions() as s:
            return s.get(Campaign, cid).status


@pytest.fixture
def world(sessions, clock):
    return World(sessions, clock)


# --- approval and life cycle -----------------------------------------------------------------
def test_only_an_approved_campaign_can_start(world):
    c = world.service.create(world.draft(), CREATOR)
    for action in (lambda: world.service.start(c["id"], CREATOR),
                   lambda: world.service.schedule(c["id"], world.clock.now + timedelta(hours=1), CREATOR)):
        with pytest.raises(CampaignError, match="not approved"):
            action()
    assert world.jobs(c["id"]) == {}


def test_creators_cannot_approve_and_nobody_approves_their_own(world):
    c = world.service.create(world.draft(), CREATOR)
    with pytest.raises(CampaignError, match="cannot approve"):
        world.service.approve(c["id"], c["updated_at"], CREATOR)
    own = world.service.create(world.draft(), APPROVER)
    with pytest.raises(CampaignError, match="different person"):
        world.service.approve(own["id"], own["updated_at"], APPROVER)


def test_an_edit_removes_the_approval_and_makes_the_editor_the_author(world):
    cid = world.approved()
    world.clock.advance(minutes=1)
    edited = world.service.edit(cid, world.draft(name="Changed"), APPROVER)
    assert (edited["approved_by"], edited["created_by"]) == (None, APPROVER.user_id)
    with pytest.raises(CampaignError, match="different person"):
        world.service.approve(cid, edited["updated_at"], APPROVER)


def test_approval_is_refused_if_the_draft_changed_after_it_was_opened(world):
    seen = world.service.create(world.draft(), CREATOR)
    world.clock.advance(minutes=1)
    world.service.edit(seen["id"], world.draft(user_ids=[1, 2, 3, 4, 5]), CREATOR)
    with pytest.raises(CampaignError, match="changed after"):
        world.service.approve(seen["id"], seen["updated_at"], APPROVER)


def test_a_started_campaign_cannot_be_edited_or_started_again(world):
    cid = world.started()
    for action in (lambda: world.service.edit(cid, world.draft(), CREATOR), lambda: world.service.start(cid, CREATOR)):
        with pytest.raises(CampaignError) as error:
            action()
        assert error.value.status_code == 409


def test_scheduled_campaign_starts_only_when_due(world):
    cid = world.approved()
    world.service.schedule(cid, world.clock.now + timedelta(hours=2), CREATOR)
    world.worker.run_once()
    assert (world.status(cid), world.client.calls) == (CampaignStatus.SCHEDULED, [])
    world.clock.advance(hours=2)
    assert world.worker.run_once() == 3
    assert len(world.client.calls) == 3


def test_schedule_must_be_in_the_future(world):
    with pytest.raises(CampaignError, match="future"):
        world.service.schedule(world.approved(), world.clock.now, CREATOR)


def test_pause_stops_sending_and_resume_continues(world):
    cid = world.started()
    world.service.pause(cid, CREATOR)
    world.clock.advance(hours=48)                     # longer than the expiry: paused time does not count
    assert world.worker.run_once() == 0
    world.service.resume(cid, CREATOR)
    assert world.worker.run_once() == 3
    assert {j.status for j in world.jobs(cid).values()} == {Status.ACCEPTED}


def test_pause_during_a_batch_stops_the_rest_of_it(world):
    cid = world.started()
    world.client.during = lambda: world.status(cid) == "RUNNING" and world.service.pause(cid, CREATOR)
    world.worker.run_once()
    assert len(world.client.calls) == 1
    assert sorted(j.status for j in world.jobs(cid).values()) == ["ACCEPTED", "PENDING", "PENDING"]


def test_cancel_skips_everything_not_sent(world):
    cid = world.started()
    claimed = world.worker.claim()
    world.service.cancel(cid, CREATOR)
    for job_id in claimed:
        world.worker.process(job_id)
    world.worker.run_once()
    assert {(j.status, j.skip_reason) for j in world.jobs(cid).values()} == {("SKIPPED", "CAMPAIGN_CANCELLED")}
    assert (world.client.calls, world.status(cid)) == ([], CampaignStatus.CANCELLED)


# --- audience --------------------------------------------------------------------------------
def test_selected_users_are_stored_once_and_get_one_message_each(world):
    cid = world.started(user_ids=[2, 1, 2])
    world.worker.run_once()
    world.worker.run_once()
    assert sorted(world.jobs(cid)) == [1, 2]
    assert sorted(c["to"] for c in world.client.calls) == ["919800001001", "919800001002"]
    assert world.status(cid) == CampaignStatus.COMPLETED


def test_a_filter_is_fixed_to_the_users_it_matched_when_saved(world):
    cid = world.approved(user_ids=None, user_filter=UserFilter(city="Mysuru"))
    world.users.facts[6] = world.users.make(6)         # registers after the approval
    saved = world.service.get(cid)
    assert (saved["user_ids"], saved["user_filter"]) == ([1, 2, 3, 4, 5], {"city": "Mysuru"})
    world.service.start(cid, CREATOR)
    assert 6 not in world.jobs(cid)


def test_empty_and_oversized_audiences_are_refused(sessions, clock):
    world = World(sessions, clock, campaign_max_recipients=2)
    for ids, message in (([], "no users"), ([1, 2, 3], "more than 2")):
        with pytest.raises(CampaignError, match=message):
            world.service.create(world.draft(user_ids=ids), CREATOR)


# --- who may receive an offer ----------------------------------------------------------------
@pytest.mark.parametrize("change, reason", [
    (dict(role_id=2), "WRONG_ROLE"), (dict(status=2), "INACTIVE_USER"), (dict(mobile_number="98000"), "INVALID_PHONE"),
    (dict(active_users_with_number=2), "SHARED_PHONE"), (dict(consent_id=None, consent_accepted=False), "NO_CONSENT"),
    (dict(consent_accepted=False), "NO_CONSENT"), (dict(consent_withdrawn=True), "CONSENT_WITHDRAWN"),
    (dict(consent_accepted=False, consent_withdrawn=True), "CONSENT_WITHDRAWN")])
def test_ineligible_users_are_skipped_with_the_reason(world, change, reason):
    world.users.change(1, **change)
    cid = world.approved(user_ids=[1, 2, 99])
    assert world.service.preview(cid)["skipped"] == {reason: 1, "USER_NOT_FOUND": 1}
    world.service.start(cid, CREATOR)
    world.worker.run_once()
    jobs = world.jobs(cid)
    assert (jobs[1].status, jobs[1].skip_reason, jobs[99].skip_reason) == ("SKIPPED", reason, "USER_NOT_FOUND")
    assert [c["to"] for c in world.client.calls] == ["919800001002"]


def test_no_consent_type_means_nobody_receives_offers(sessions, clock):
    world = World(sessions, clock, whatsapp_sending_enabled=False, marketing_consent_type="")
    assert {j.skip_reason for j in world.jobs(world.started()).values()} == {"CONSENT_NOT_CONFIGURED"}


def test_only_test_numbers_receive_offers_while_restricted(sessions, clock):
    world = World(sessions, clock, whatsapp_restrict_to_test_recipients=True, whatsapp_test_recipients="+919800001002")
    world.started()
    world.worker.run_once()
    assert [c["to"] for c in world.client.calls] == ["919800001002"]


def test_consent_withdrawn_after_the_start_blocks_the_message(world):
    cid = world.started()
    world.users.change(1, consent_withdrawn=True)
    world.worker.run_once()
    assert world.jobs(cid)[1].skip_reason == "CONSENT_WITHDRAWN"
    assert len(world.client.calls) == 2


def test_minimum_days_between_offers(sessions, clock):
    world = World(sessions, clock, campaign_min_days_between_offers=7)
    world.started(user_ids=[1])
    world.worker.run_once()
    clock.advance(days=3)
    second = world.started(user_ids=[1, 2])
    assert {u: j.skip_reason for u, j in world.jobs(second).items()} == {1: "RECENT_OFFER", 2: None}
    clock.advance(days=5)
    assert world.jobs(world.started(user_ids=[1]))[1].skip_reason is None


# --- the message -----------------------------------------------------------------------------
def test_message_components(world):
    template = CampaignTemplates.from_dict({"templates": [{**TEMPLATE, "header": "IMAGE"}]}).get("offer", "en")
    assert template.components("SAVE20", {"discount": "20%"}, "https://cdn.example/x.png") == [
        {"type": "header", "parameters": [{"type": "image", "image": {"link": "https://cdn.example/x.png"}}]},
        {"type": "body", "parameters": [{"type": "text", "text": "20%", "parameter_name": "discount"},
                                        {"type": "text", "text": "SAVE20", "parameter_name": "coupon_code"}]},
        {"type": "button", "sub_type": "quick_reply", "index": 0, "parameters": [{"type": "payload", "payload": "STOP_OFFERS"}]},
        {"type": "button", "sub_type": "copy_code", "index": 1, "parameters": [{"type": "coupon_code", "coupon_code": "SAVE20"}]}]
    assert template.preview("SAVE20", {"discount": "20%"}) == "Get 20% off with SAVE20"


@pytest.mark.parametrize("change", [
    dict(coupon_code=None), dict(coupon_code="SAVE 20"), dict(coupon_code="A" * 21), dict(template_parameters={}),
    dict(template_parameters={"discount": "20%", "other": "x"}), dict(template_parameters={"discount": "a\nb"}),
    dict(header_media_url="https://cdn.example/x.png"), dict(template_name="unknown")])
def test_values_that_do_not_fit_the_template_are_refused(world, change):
    with pytest.raises(CampaignError) as error:
        world.service.create(world.draft(**change), CREATOR)
    assert error.value.status_code == 422


def test_header_link_must_be_https():
    template = CampaignTemplates.from_dict({"templates": [{**TEMPLATE, "header": "IMAGE"}]}).get("offer", "en")
    for link in (None, "http://cdn.example/x.png"):
        with pytest.raises(CampaignContentError):
            template.validate("SAVE20", {"discount": "20%"}, link)


@pytest.mark.parametrize("change", [dict(stop_button_index=None), dict(coupon_button_index=0), dict(header="PDF"),
                                    dict(body_parameters=["discount"]), dict(name="")])
def test_wrong_template_definitions_are_refused(change):
    with pytest.raises(CampaignTemplateError):
        CampaignTemplates.from_dict({"templates": [{**TEMPLATE, **change}]})


def test_example_templates_file_is_valid():
    assert len(CampaignTemplates.from_file("campaign_templates.example.json").all()) == 1


def test_client_uses_the_campaign_number_and_reads_the_message_status():
    sent = []

    def answer(request):
        sent.append(request)
        return httpx.Response(200, json={"messages": [{"id": "wamid.x", "message_status": "held_for_quality_assessment"}]})

    client = WhatsAppClient(make_settings(), httpx.Client(transport=httpx.MockTransport(answer)))
    outcome = client.send_template("919800001001", "offer", "en", [], "id", "CAMPAIGN_NUMBER")
    client.send_template("919800001001", "alert", "en", [], "id")
    assert [r.url.path for r in sent] == ["/v23.0/CAMPAIGN_NUMBER/messages", "/v23.0/PNID/messages"]
    assert (outcome.wamid, outcome.message_status) == ("wamid.x", "held_for_quality_assessment")
    assert json.loads(sent[0].content)["template"]["name"] == "offer"


# --- templates read from Meta ----------------------------------------------------------------
def meta_template(**changes):
    """Shaped like Meta's answer for a real approved template."""
    return {**{"name": "glixify_offer", "parameter_format": "NAMED", "language": "en", "status": "APPROVED",
               "category": "MARKETING", "id": "1", "components": [
                   {"type": "BODY", "text": "Get {{discount}} off. Use {{coupon_code}} before {{expiry_date}}.",
                    "example": {"body_text_named_params": [{"param_name": "discount", "example": "20%"}]}},
                   {"type": "BUTTONS", "buttons": [{"type": "QUICK_REPLY", "text": "Stop offers"},
                                                   {"type": "COPY_CODE", "text": "Copy offer code", "example": ["SAVE20"]}]}]},
            **changes}


class FakeMeta:
    def __init__(self, *pages):
        self.pages, self.requests, self.error, self.now = list(pages), [], None, 0.0
        self.templates = MetaTemplates(make_settings(), httpx.Client(transport=httpx.MockTransport(self.answer)),
                                       clock=lambda: self.now)

    def answer(self, request):
        self.requests.append(request)
        if self.error:
            return self.error
        index = int(request.url.params.get("after", 0))
        paging = {"cursors": {"after": str(index + 1)}}
        if index + 1 < len(self.pages):
            paging["next"] = "https://elsewhere.example/?access_token=secret"
        return httpx.Response(200, json={"data": self.pages[index], "paging": paging})


def test_an_approved_template_is_read_from_meta():
    meta = FakeMeta([meta_template()])
    t = meta.templates.get("glixify_offer", "en")
    assert (t.parameters, t.typed_parameters, t.named, t.needs_coupon) == (
        ("discount", "coupon_code", "expiry_date"), ["discount", "expiry_date"], True, True)
    assert (t.stop_button_index, t.coupon_button_index, t.header) == (0, 1, None)
    assert meta.requests[0].url.path == "/v23.0/WABA/message_templates"
    assert meta.requests[0].headers["authorization"] == "Bearer test-token"


def test_numbered_templates_and_media_headers_are_understood():
    body = {"type": "BODY", "text": "{{2}} then {{1}}"}
    meta = FakeMeta([meta_template(parameter_format="POSITIONAL", components=[
        {"type": "HEADER", "format": "IMAGE"}, body, {"type": "FOOTER", "text": "Glixify"},
        {"type": "BUTTONS", "buttons": [{"type": "URL", "text": "Open", "url": "https://glixify.example"},
                                        {"type": "QUICK_REPLY", "text": "STOP OFFERS"}]}])])
    t = meta.templates.all()[0]
    assert (t.parameters, t.named, t.header, t.stop_button_index, t.needs_coupon) == (("1", "2"), False, "IMAGE", 1, False)


BUTTONS = meta_template()["components"][1]


@pytest.mark.parametrize("changes, reason", [
    (dict(status="PENDING"), "PENDING"), (dict(status="PAUSED"), "PAUSED"),
    (dict(components=meta_template()["components"][:1]), "Stop offers"),
    (dict(components=[{"type": "CAROUSEL"}, BUTTONS]), "carousel"),
    (dict(components=[{"type": "HEADER", "format": "DOCUMENT"}, BUTTONS]), "document"),
    (dict(components=[{"type": "BODY", "text": "x"}, {"type": "BUTTONS", "buttons": [
        {"type": "URL", "url": "https://x.example/{{1}}"}]}]), "button 1")])
def test_marketing_templates_that_cannot_be_used_are_listed_with_the_reason(changes, reason):
    meta = FakeMeta([meta_template(**changes)])
    assert meta.templates.all() == []
    assert reason in meta.templates.unusable()[0]["reason"]


def test_alert_templates_never_appear():
    meta = FakeMeta([meta_template(name="glucose_alert", category="UTILITY")])
    assert (meta.templates.all(), meta.templates.unusable()) == ([], [])


def test_every_page_is_read_without_following_metas_link():
    meta = FakeMeta([meta_template(name="a")], [meta_template(name="b")])
    assert [t.name for t in meta.templates.all()] == ["a", "b"]
    assert {r.url.host for r in meta.requests} == {"graph.facebook.com"}


def test_the_list_is_kept_for_a_minute_and_survives_a_short_meta_failure():
    meta = FakeMeta([])
    assert meta.templates.all() == []
    meta.pages = [[meta_template()]]
    assert meta.templates.all() == [] and len(meta.requests) == 1
    meta.now = 61
    assert len(meta.templates.all()) == 1                      # the new template has appeared
    meta.error = httpx.Response(500, json={"error": {"code": 2, "message": "temporary"}})
    meta.now = 200
    assert len(meta.templates.all()) == 1
    meta.now = 700
    with pytest.raises(TemplatesUnavailable, match="error 2: temporary"):
        meta.templates.all()


def test_unreadable_templates_give_503_and_the_worker_waits(api, world):
    cid = world.started(user_ids=[1])
    meta = FakeMeta([])
    meta.error = httpx.Response(401, json={"error": {"code": 190, "message": "token expired"}})
    world.service.templates = meta.templates
    for answer in (api.get("/api/v1/campaign-options", headers=as_(CREATOR)),
                   api.post("/api/v1/campaigns", json=BODY, headers=as_(CREATOR))):
        assert answer.status_code == 503 and "token expired" in answer.json()["detail"]
    world.worker.run_once()
    assert (world.jobs(cid)[1].status, world.status(cid), world.client.calls) == ("PENDING", "RUNNING", [])
    world.service.templates = CampaignTemplates.from_dict({"templates": [TEMPLATE]})
    world.clock.advance(minutes=2)
    world.worker.run_once()
    assert world.jobs(cid)[1].status == "ACCEPTED"


# --- worker ----------------------------------------------------------------------------------
def test_dry_run_calls_nobody_and_is_never_sent_later(sessions, clock):
    world = World(sessions, clock, whatsapp_sending_enabled=False)
    cid = world.started()
    world.worker.run_once()
    world.worker.run_once()
    assert {j.status for j in world.jobs(cid).values()} == {Status.DRY_RUN}
    assert world.status(cid) == CampaignStatus.COMPLETED
    live = World(sessions, clock)
    live.worker.run_once()
    assert (world.client.calls, live.client.calls) == ([], [])


def test_sent_message_records_only_limited_details(world):
    cid = world.started(user_ids=[1])
    world.worker.run_once()
    job = world.jobs(cid)[1]
    assert (job.status, job.wamid, job.phone_last4, job.country_code, job.consent_reference, job.meta_message_status) == (
        "ACCEPTED", "wamid.c1", "1001", "91", "consent_master:10", "accepted")
    assert world.client.calls[0]["id"] == str(job.id)
    with world.sessions() as s:
        events = s.scalars(select(CampaignRecipientEvent.to_status).order_by(CampaignRecipientEvent.id)).all()
    assert events == ["PENDING", "IN_PROGRESS", "SUBMITTING", "ACCEPTED"]


def test_waiting_alerts_go_first(world, recipients, templates, clock, sessions):
    world.started()
    AlertProcessor(sessions, recipients, templates, make_settings(), clock).process_alert(alert(1, clock))
    assert world.worker.run_once() == 0
    with sessions.begin() as s:
        for n in s.scalars(select(Notification)):
            n.status = Status.ACCEPTED
    assert world.worker.run_once() == 3


def test_an_expired_waiting_alert_does_not_block_campaigns_forever(world, recipients, templates, clock, sessions):
    world.started()
    AlertProcessor(sessions, recipients, templates, make_settings(), clock).process_alert(alert(1, clock))
    clock.advance(minutes=31)
    assert world.worker.run_once() == 3


def test_temporary_error_is_retried_then_succeeds(world):
    world.client.outcomes = [SendOutcome("retryable", error_code=130429, detail="rate limit")]
    cid = world.started(user_ids=[1])
    world.worker.run_once()
    assert (world.jobs(cid)[1].status, world.status(cid)) == ("PENDING", "RUNNING")
    world.clock.advance(minutes=1)
    world.worker.run_once()
    assert (world.jobs(cid)[1].status, world.jobs(cid)[1].attempt_count) == ("ACCEPTED", 2)


def test_retries_are_limited(world):
    world.client.outcomes = [SendOutcome("retryable", error_code=130429, detail="rate limit")] * 9
    cid = world.started(user_ids=[1])
    for _ in range(9):
        world.worker.run_once()
        world.clock.advance(minutes=11)
    assert (world.jobs(cid)[1].status, len(world.client.calls)) == ("FAILED", 5)


def test_unknown_outcome_is_never_resent(world):
    world.client.outcomes = [SendOutcome("unknown", detail="no response")]
    cid = world.started(user_ids=[1])
    for _ in range(3):
        world.worker.run_once()
        world.clock.advance(minutes=10)
    assert (world.jobs(cid)[1].status, len(world.client.calls)) == ("UNKNOWN", 1)


def test_worker_crash_after_submitting_becomes_unknown(world):
    cid = world.started(user_ids=[1])

    def crash():
        raise RuntimeError("process killed")
    world.client.during = crash
    world.worker.run_once()
    assert world.jobs(cid)[1].status == "SUBMITTING"
    world.clock.advance(minutes=5)
    world.worker.run_once()
    assert (world.jobs(cid)[1].status, len(world.client.calls)) == ("UNKNOWN", 1)


def test_an_error_that_affects_everyone_pauses_the_campaign(world):
    world.client.outcomes = [SendOutcome("permanent", error_code=132015, detail="132015: template paused")]
    cid = world.started()
    world.worker.run_once()
    assert (world.status(cid), len(world.client.calls)) == ("PAUSED", 1)
    assert sorted(j.status for j in world.jobs(cid).values()) == ["FAILED", "PENDING", "PENDING"]


def test_one_bad_recipient_does_not_stop_the_others(world):
    world.client.outcomes = [SendOutcome("permanent", error_code=131026, detail="131026: undeliverable")]
    cid = world.started()
    world.worker.run_once()
    assert sorted(j.status for j in world.jobs(cid).values()) == ["ACCEPTED", "ACCEPTED", "FAILED"]


def test_invalid_token_pauses_the_worker(world):
    world.client.outcomes = [SendOutcome("auth", error_code=190, detail="190: expired")]
    cid = world.started()
    world.worker.run_once()
    assert (len(world.client.calls), {j.status for j in world.jobs(cid).values()}) == (1, {"PENDING"})
    world.clock.advance(minutes=6)
    world.worker.run_once()
    assert {j.status for j in world.jobs(cid).values()} == {"ACCEPTED"}


def test_messages_expire(world):
    cid = world.started()
    world.clock.advance(hours=25)
    world.worker.run_once()
    assert ({j.status for j in world.jobs(cid).values()}, world.client.calls) == ({"EXPIRED"}, [])


def test_two_workers_never_send_the_same_message(world):
    world.started()
    other = CampaignSender(world.sessions, world.service, world.client, world.settings, world.clock, sleep=lambda _: None)
    first, second = world.worker.claim(), other.claim()
    assert (len(first), second) == (3, [])
    for job_id in first:
        world.worker.process(job_id)
        other.process(job_id)
    assert len(world.client.calls) == 3


def test_removed_template_pauses_instead_of_failing(world):
    cid = world.started()
    world.service.templates = CampaignTemplates([])
    world.worker.run_once()
    assert (world.status(cid), world.client.calls) == ("PAUSED", [])
    assert {j.status for j in world.jobs(cid).values()} == {"PENDING"}


# --- webhooks and opt-outs -------------------------------------------------------------------
def test_delivery_statuses_reach_the_campaign_report(world):
    cid = world.started()
    world.worker.run_once()
    priced = status("wamid.c1", "delivered")
    priced["pricing"] = {"billable": True, "category": "marketing", "pricing_model": "PMP"}
    world.webhook.handle(envelope([status("wamid.c1", "sent"), priced, status("wamid.c1", "read"),
                                   status("wamid.c2", "sent"), status("wamid.c3", "failed", code=131049)]))
    report = world.service.report(cid)
    assert [report[k] for k in ("accepted", "sent", "delivered", "read", "billable")] == [3, 2, 1, 1, 1]
    assert report["failed_by_error_code"] == {"131049": 1}
    assert world.jobs(cid)[1].pricing_category == "marketing"
    with world.sessions() as s:
        assert s.scalar(select(func.count()).where(StatusEvent.campaign_recipient_id.is_not(None))) == 5
        assert s.scalar(select(func.count()).where(StatusEvent.notification_id.is_not(None))) == 0


def test_lost_response_is_resolved_by_a_webhook(world):
    world.client.outcomes = [SendOutcome("unknown", detail="no response")]
    cid = world.started(user_ids=[1])
    world.worker.run_once()
    world.webhook.handle(envelope([status("wamid.late", "delivered", callback=world.client.calls[0]["id"])]))
    assert (world.jobs(cid)[1].status, world.jobs(cid)[1].wamid) == ("DELIVERED", "wamid.late")


def test_webhooks_of_a_separate_campaign_number_are_accepted(sessions, clock):
    world = World(sessions, clock, campaign_phone_number_id="CAMPAIGN")
    cid = world.started(user_ids=[1])
    world.worker.run_once()
    assert world.client.calls[0]["sender"] == "CAMPAIGN"
    world.webhook.handle(envelope([status("wamid.c1", "delivered")], phone_id="CAMPAIGN"))
    assert world.jobs(cid)[1].status == "DELIVERED"
    assert world.webhook.handle(envelope([status("wamid.c1", "read")], phone_id="OTHER")) == {"ignored_other_number": 1}


BUTTON = {"from": "919800000100", "type": "button", "button": {"payload": "STOP_OFFERS", "text": "Stop offers"}}
TYPED = {"from": "919800000100", "type": "text", "text": {"body": "stop offers"}}


@pytest.mark.parametrize("message", [BUTTON, TYPED])
def test_stopping_offers_never_stops_glucose_alerts(world, directory, message):
    world.users.change(1, mobile_number="+919800000100")       # the same person as alert patient 100
    assert world.webhook.handle(envelope(messages=[message, message])) == {"marketing_opt_out": 2}
    with world.sessions() as s:
        assert s.scalar(select(func.count()).select_from(MarketingOptOut)) == 1
        assert s.scalar(select(func.count()).select_from(OptOut)) == 0
        assert RecipientService(directory, make_settings()).check(s, PATIENT, PATIENT, Role.PATIENT).ok
        assert world.service.eligibility.check(s, 1).skip_reason == "OFFERS_OPTED_OUT"


def test_typed_stop_still_stops_everything(world):
    world.webhook.handle(envelope(messages=[{"from": "919800001001", "type": "text", "text": {"body": "STOP"}}]))
    assert world.jobs(world.started())[1].skip_reason == "OPTED_OUT"


def test_whatsapp_marketing_preference_and_error_131050_stop_offers(world):
    payload = envelope()
    payload["entry"][0]["changes"] = [{"field": "user_preferences", "value": {
        "metadata": {"phone_number_id": "PNID"}, "user_preferences": [
            {"wa_id": "919800001001", "category": "marketing_messages", "value": "stop"},
            {"wa_id": "919800001004", "category": "marketing_messages", "value": "resume"}]}}]
    assert world.webhook.handle(payload) == {"marketing_opt_out": 1, "ignored_preference": 1}
    world.client.outcomes = [SendOutcome("permanent", error_code=131050, detail="131050: stopped")]
    world.started(user_ids=[2, 3])
    world.worker.run_once()
    with world.sessions() as s:
        checks = world.service.eligibility.check_many(s, [1, 2, 3, 4])
    assert [str(checks[i].skip_reason) for i in (1, 2, 3, 4)] == ["OFFERS_OPTED_OUT", "OFFERS_OPTED_OUT", "None", "None"]


def test_other_button_replies_are_ignored(world):
    other = {"from": "919800001001", "type": "button", "button": {"payload": "HELLO"}}
    assert world.webhook.handle(envelope(messages=[other])) == {"ignored_inbound": 1}


# --- API -------------------------------------------------------------------------------------
BODY = {"name": "Diwali", "template_name": "offer", "template_language": "en", "coupon_code": "SAVE20",
        "template_parameters": {"discount": "20%"}, "user_ids": [1, 2]}


def as_(who):
    return {"Authorization": f"Bearer {who.key}"}


@pytest.fixture
def api(world):
    app.dependency_overrides.update({get_settings: lambda: world.settings, campaign_service: lambda: world.service,
                                     status_service: lambda: world.webhook})
    import app.api.campaigns as module   # the API builds its service through this name
    original, module.campaign_service = module.campaign_service, lambda: world.service
    yield TestClient(app)
    module.campaign_service = original
    app.dependency_overrides.clear()


def test_api_flow_from_draft_to_opt_out(api, world):
    created = api.post("/api/v1/campaigns", json=BODY, headers=as_(CREATOR))
    assert created.status_code == 201
    url = f"/api/v1/campaigns/{created.json()['id']}"
    assert api.get(f"{url}/preview", headers=as_(CREATOR)).json()["would_send"] == 2
    seen = {"updated_at": created.json()["updated_at"]}
    assert api.post(f"{url}/approve", json=seen, headers=as_(CREATOR)).status_code == 403
    assert api.post(f"{url}/approve", json=seen, headers=as_(APPROVER)).status_code == 200
    assert api.post(f"{url}/start", headers=as_(CREATOR)).json()["status"] == "RUNNING"
    world.worker.run_once()
    assert post(api, envelope([status("wamid.c1", "delivered")], [{**BUTTON, "from": "919800001001"}])).status_code == 200
    assert api.get(f"{url}/report", headers=as_(CREATOR)).json()["delivered"] == 1
    listed = api.get(f"{url}/recipients?status=DELIVERED", headers=as_(CREATOR)).json()
    assert [r["phone_last4"] for r in listed["recipients"]] == ["1001"]
    users = api.get("/api/v1/campaign-users", headers=as_(CREATOR)).json()["users"]
    assert (users[0]["reason"], users[1]["can_receive"]) == ("OFFERS_OPTED_OUT", True)
    assert "9800001" not in json.dumps(users)                 # full numbers are never returned


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer wrong"}, {"Authorization": CREATOR.key}])
def test_api_needs_a_valid_key(api, headers):
    for method, path in (("GET", "campaigns"), ("GET", "campaign-users"), ("POST", "campaigns"), ("GET", "campaign-options")):
        assert api.request(method, f"/api/v1/{path}", headers=headers).status_code == 401


@pytest.mark.parametrize("operators", ["", "501:CREATOR:short", "x:CREATOR:" + "k" * 30, "1:BOSS:" + "k" * 30,
                                       f"1:CREATOR:{'k' * 30},1:APPROVER:{'z' * 30}", f"1:CREATOR:{'k' * 30},2:APPROVER:{'k' * 30}"])
def test_missing_or_wrong_operators_disable_only_the_campaign_api(api, world, operators):
    world.settings.campaign_operators = operators
    assert api.get("/api/v1/campaigns", headers=as_(CREATOR)).status_code == 503


@pytest.mark.parametrize("change", [{"user_filter": {}}, {"user_ids": None}, {"name": " "}, {"unexpected": 1},
                                    {"user_ids": None, "user_filter": {"hba1c": 9}}, {"user_ids": [-1]}])
def test_invalid_requests_are_refused(api, world, change):
    assert api.post("/api/v1/campaigns", json={**BODY, **change}, headers=as_(CREATOR)).status_code == 422
    with world.sessions() as s:
        assert s.scalar(select(func.count()).select_from(Campaign)) == 0


def test_test_message_goes_only_to_approved_test_numbers(api, world):
    world.settings.whatsapp_test_recipients = "+919800009999"
    url = f"/api/v1/campaigns/{api.post('/api/v1/campaigns', json=BODY, headers=as_(CREATOR)).json()['id']}/test"
    assert api.post(url, json={"phone": "+919800001001"}, headers=as_(CREATOR)).status_code == 422
    assert api.post(url, json={"phone": "+919800009999"}, headers=as_(CREATOR)).json()["result"] == "ACCEPTED"
    world.settings.whatsapp_sending_enabled = False
    assert api.post(url, json={"phone": "+919800009999"}, headers=as_(CREATOR)).json()["result"] == "DRY_RUN"
    assert [c["to"] for c in world.client.calls] == ["919800009999"]


def test_unknown_campaign_is_404(api):
    assert api.get(f"/api/v1/campaigns/{uuid.uuid4()}", headers=as_(CREATOR)).status_code == 404


# --- Glixify MySQL ---------------------------------------------------------------------------
def test_user_directory_only_reads():
    source = inspect.getsource(user_directory)
    queries = [" ".join(n.value for n in ast.walk(node) if isinstance(n, ast.Constant) and isinstance(n.value, str))
               for node in ast.walk(ast.parse(source))
               if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "text"]
    assert len(queries) == 4
    for sql in queries:
        assert sql.startswith("SELECT ")
        assert not re.search(r"\b(INSERT|UPDATE|DELETE|REPLACE|ALTER|DROP|CREATE|TRUNCATE|CALL)\b", sql.upper())


def test_filter_values_are_bound_parameters():
    directory = user_directory.UserDirectory(None, make_settings(marketing_consent_type="WHATSAPP_MARKETING"))
    evil = "x' OR 1=1 --"
    where, params = directory._where(UserFilter(search=evil, city=evil, state=evil, with_consent=True,
                                                registered_from=datetime(2026, 1, 1, tzinfo=UTC).date()))
    assert "1=1" not in where and params["city"] == evil
    assert directory._where(UserFilter(search="50%_"))[1]["name"] == r"%50\%\_%"
    assert directory._where(UserFilter(city="Pune \U0001F600"))[1]["city"] == "Pune \ufffd"   # emoji break utf8mb3