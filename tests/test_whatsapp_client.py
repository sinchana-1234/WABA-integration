import json

import httpx
import pytest
import respx

from app.integrations.whatsapp_client import WhatsAppClient
from tests.conftest import make_settings

URL = "https://graph.facebook.com/v23.0/PNID/messages"


@pytest.fixture
def client():
    return WhatsAppClient(make_settings(), httpx.Client(timeout=1))


def send(client):
    components = [{"type": "body", "parameters": [{"type": "text", "text": "A1"}]}]
    return client.send_template("919800000100", "low_l2_patient", "en", components, "job-123")


def error(code, status=400, title="t"):
    return httpx.Response(status, json={"error": {"code": code, "message": title, "type": "OAuthException"}})


@respx.mock
def test_success_returns_message_id_and_sends_expected_request(client):
    route = respx.post(URL).mock(return_value=httpx.Response(
        200, json={"messaging_product": "whatsapp", "messages": [{"id": "wamid.1", "message_status": "accepted"}]}))
    outcome = send(client)
    assert (outcome.kind, outcome.wamid) == ("accepted", "wamid.1")
    request = route.calls.last.request
    body = json.loads(request.content)
    assert request.headers["Authorization"] == "Bearer test-token"
    assert body["to"] == "919800000100" and body["type"] == "template"
    assert body["template"]["name"] == "low_l2_patient"
    assert body["biz_opaque_callback_data"] == "job-123"


@pytest.mark.parametrize("code,kind", [
    (130429, "retryable"),   # throughput limit
    (131056, "retryable"),   # pair rate limit
    (190, "auth"),           # access token invalid or expired
    (132001, "permanent"),   # template does not exist
    (131026, "permanent"),   # message undeliverable
])
@respx.mock
def test_meta_errors_are_classified(client, code, kind):
    respx.post(URL).mock(return_value=error(code))
    outcome = send(client)
    assert (outcome.kind, outcome.error_code) == (kind, code)


@respx.mock
def test_connection_failure_before_sending_is_retryable(client):
    respx.post(URL).mock(side_effect=httpx.ConnectError("refused"))
    assert send(client).kind == "retryable"


@respx.mock
def test_timeout_after_sending_is_unknown(client):
    respx.post(URL).mock(side_effect=httpx.ReadTimeout("no response"))
    assert send(client).kind == "unknown"


@respx.mock
def test_server_error_without_meta_error_body_is_unknown(client):
    respx.post(URL).mock(return_value=httpx.Response(502, text="Bad gateway"))
    assert send(client).kind == "unknown"


@respx.mock
def test_error_detail_never_contains_the_token(client):
    respx.post(URL).mock(return_value=error(132000, title="Number of parameters does not match"))
    outcome = send(client)
    assert "test-token" not in (outcome.detail or "")
