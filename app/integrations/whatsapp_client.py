"""Meta WhatsApp Cloud API client: sends one template message and classifies the result.

Error codes are grouped by what the worker should do. Check the groups against
Meta's error-code reference when upgrading the Graph API version.
"""
import logging
from dataclasses import dataclass
from typing import Literal

import httpx

from app.config import Settings

log = logging.getLogger(__name__)

# Access token or permission problems: nothing is sent until someone fixes the credential.
AUTH_ERROR_CODES = frozenset({0, 3, 10, 190, 200})
# Rate limits and temporary Meta-side errors: safe to retry later.
RETRYABLE_ERROR_CODES = frozenset({4, 80007, 130429, 131000, 131016, 131056, 133004})

Kind = Literal["accepted", "retryable", "auth", "permanent", "unknown"]


@dataclass(frozen=True)
class SendOutcome:
    kind: Kind
    wamid: str | None = None
    error_code: int | None = None
    detail: str | None = None
    message_status: str | None = None   # Meta's message_status, e.g. accepted or held_for_quality_assessment


class WhatsAppClient:
    def __init__(self, settings: Settings, http: httpx.Client | None = None):
        self._base = f"https://graph.facebook.com/{settings.meta_graph_api_version}"
        self._default_sender = settings.whatsapp_phone_number_id
        self._headers = {"Authorization": f"Bearer {settings.whatsapp_access_token}"}
        self._http = http or httpx.Client(timeout=settings.whatsapp_http_timeout_seconds)

    def send_template(self, to_digits: str, template_name: str, language: str,
                      components: list[dict], correlation_id: str,
                      sender_id: str | None = None) -> SendOutcome:
        template: dict = {"name": template_name, "language": {"code": language}}
        if components:
            template["components"] = components
        body = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": to_digits,
            "type": "template",
            "template": template,
            # Echoed back by Meta in status webhooks: links a lost response to this job.
            "biz_opaque_callback_data": correlation_id,
        }
        try:
            response = self._http.post(f"{self._base}/{sender_id or self._default_sender}/messages", json=body, headers=self._headers)
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as exc:
            # The request never reached Meta, so a retry cannot cause a duplicate.
            return SendOutcome("retryable", detail=f"not sent: {type(exc).__name__}")
        except httpx.HTTPError as exc:
            # The request may have reached Meta; the outcome is unknown.
            return SendOutcome("unknown", detail=f"no response: {type(exc).__name__}")
        return self._classify(response)

    @staticmethod
    def _classify(response: httpx.Response) -> SendOutcome:
        try:
            data = response.json()
        except ValueError:
            data = None
        if response.status_code == 200 and isinstance(data, dict):
            messages = data.get("messages") or []
            if messages and messages[0].get("id"):
                return SendOutcome("accepted", wamid=messages[0]["id"],
                                   message_status=messages[0].get("message_status"))
        if not isinstance(data, dict) or not isinstance(data.get("error"), dict):
            return SendOutcome("unknown", detail=f"unexpected response, HTTP {response.status_code}")

        error = data["error"]
        code = error.get("code")
        title = error.get("error_user_title") or error.get("message") or "error"
        detail = f"{code}: {title}"[:300]
        if code in AUTH_ERROR_CODES:
            log.critical("WhatsApp credential or permission error %s; sending paused", code)
            return SendOutcome("auth", error_code=code, detail=detail)
        if code in RETRYABLE_ERROR_CODES:
            return SendOutcome("retryable", error_code=code, detail=detail)
        return SendOutcome("permanent", error_code=code, detail=detail)