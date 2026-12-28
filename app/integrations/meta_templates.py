"""The Marketing templates of our WhatsApp account, read from Meta.

Only templates a campaign can really send are offered: approved by Meta, in the Marketing
category (so alert templates never appear) and with a "Stop offers" quick-reply button.
Other Marketing templates are listed with the reason they cannot be used.
"""
import logging
import threading
import time
from collections.abc import Callable

import httpx

from app.config import Settings
from app.services.campaign_templates import (PLACEHOLDER, CampaignTemplate, TemplatesUnavailable)

log = logging.getLogger(__name__)

_FRESH_SECONDS = 60     # a newly approved template appears within a minute
_STALE_SECONDS = 600    # how long the last list may be used while Meta cannot be reached
_SENDABLE_BUTTONS = {"QUICK_REPLY", "COPY_CODE", "URL", "PHONE_NUMBER"}


class _Unusable(ValueError):
    pass


def _parse(raw: dict, stop_text: str) -> CampaignTemplate:
    if raw.get("status") != "APPROVED":
        raise _Unusable(f"status is {raw.get('status')}, not APPROVED")
    named = str(raw.get("parameter_format", "")).upper() == "NAMED"
    body, header, stop, coupon = None, None, None, None
    for part in raw.get("components", []):
        kind = str(part.get("type", "")).upper()
        if kind == "BODY":
            body = part.get("text")
        elif kind == "HEADER":
            media = str(part.get("format", "")).upper()
            if media in ("IMAGE", "VIDEO"):
                header = media
            elif media != "TEXT" or PLACEHOLDER.search(part.get("text") or ""):
                raise _Unusable(f"its {media.lower()} header is not supported")
        elif kind == "BUTTONS":
            for index, button in enumerate(part.get("buttons", [])):
                button_type = str(button.get("type", "")).upper()
                if button_type not in _SENDABLE_BUTTONS or PLACEHOLDER.search(button.get("url") or ""):
                    raise _Unusable(f"its button {index + 1} is not supported")
                if button_type == "COPY_CODE":
                    coupon = index
                elif button_type == "QUICK_REPLY" and (button.get("text") or "").strip().lower() == stop_text.lower():
                    stop = index
        elif kind != "FOOTER":
            raise _Unusable(f"its {kind.lower()} part is not supported")
    if not body:
        raise _Unusable("it has no body text")
    if stop is None:
        raise _Unusable(f'it has no "{stop_text}" quick-reply button')
    parameters = list(dict.fromkeys(PLACEHOLDER.findall(body)))   # in order, each once
    if not named:
        parameters.sort(key=int)
    return CampaignTemplate(raw["name"], raw["language"], body, tuple(parameters), named, header, coupon, stop)


class MetaTemplates:
    source = "meta"

    def __init__(self, settings: Settings, http: httpx.Client | None = None,
                 clock: Callable[[], float] = time.monotonic):
        self._url = (f"https://graph.facebook.com/{settings.meta_graph_api_version}/"
                     f"{settings.whatsapp_business_account_id}/message_templates")
        self._headers = {"Authorization": f"Bearer {settings.whatsapp_access_token}"}
        self._http = http or httpx.Client(timeout=settings.whatsapp_http_timeout_seconds)
        self._stop_text = settings.campaign_stop_button_text
        self._clock = clock
        self._lock = threading.Lock()
        self._loaded_at: float | None = None
        self._usable: dict[tuple[str, str], CampaignTemplate] = {}
        self._unusable: list[dict] = []

    def get(self, name: str, language: str) -> CampaignTemplate | None:
        self._refresh()
        return self._usable.get((name, language))

    def all(self) -> list[CampaignTemplate]:
        self._refresh()
        return list(self._usable.values())

    def unusable(self) -> list[dict]:
        self._refresh()
        return list(self._unusable)

    def _refresh(self) -> None:
        with self._lock:
            now = self._clock()
            age = None if self._loaded_at is None else now - self._loaded_at
            if age is not None and age < _FRESH_SECONDS:
                return
            try:
                rows = self._download()
            except TemplatesUnavailable as exc:
                if age is None or age > _STALE_SECONDS:
                    raise
                log.warning("%s; using the list read %.0f seconds ago", exc, age)
                return
            usable, unusable = {}, []
            for raw in rows:
                if str(raw.get("category", "")).upper() != "MARKETING":
                    continue
                try:
                    template = _parse(raw, self._stop_text)
                    usable[(template.name, template.language)] = template
                except (_Unusable, ValueError) as exc:
                    unusable.append({"name": raw.get("name"), "language": raw.get("language"), "reason": str(exc)})
            self._usable, self._unusable, self._loaded_at = usable, unusable, now

    def _download(self) -> list[dict]:
        rows, params = [], {"fields": "name,language,status,category,parameter_format,components", "limit": "100"}
        for _ in range(50):    # an account has far fewer pages; this only prevents an endless loop
            try:
                response = self._http.get(self._url, params=params, headers=self._headers)
                data = response.json()
            except (httpx.HTTPError, ValueError) as exc:
                raise TemplatesUnavailable(f"templates could not be read from Meta ({type(exc).__name__})")
            if response.status_code != 200 or not isinstance(data, dict) or "data" not in data:
                error = (data.get("error") if isinstance(data, dict) else None) or {}
                raise TemplatesUnavailable(f"templates could not be read from Meta (error {error.get('code')}: "
                                           f"{error.get('message', f'HTTP {response.status_code}')})")
            rows += data["data"]
            paging = data.get("paging") or {}
            after = (paging.get("cursors") or {}).get("after")
            if not paging.get("next") or not after:
                break
            params = {**params, "after": after}   # never follows Meta's "next" link: it may contain the token
        return rows