"""The approved Marketing templates a campaign may use, and the message built from one.

They are read from Meta (app/integrations/meta_templates.py). Without Meta credentials, for example
for a dry run on a developer's computer, they come from a JSON file (campaign_templates.example.json).
Every template must have a "Stop offers" quick-reply button.
"""
import json
import re
from dataclasses import dataclass
from pathlib import Path

STOP_OFFERS_PAYLOAD = "STOP_OFFERS"   # sent back by Meta when the "Stop offers" button is tapped
COUPON_PARAMETER = "coupon_code"      # filled from the campaign's coupon code, never typed separately
MAX_COUPON_LENGTH = 20                # Meta's limit for the copy-code button

PLACEHOLDER = re.compile(r"\{\{\s*(\w+)\s*\}\}")


class CampaignTemplateError(ValueError):
    """The templates file is wrong."""


class TemplatesUnavailable(RuntimeError):
    """The templates cannot be read right now."""


class CampaignContentError(ValueError):
    """A campaign's values do not fit its template."""


@dataclass(frozen=True)
class CampaignTemplate:
    name: str
    language: str
    body_text: str                       # as approved, with {{parameter}} placeholders; used for the preview
    parameters: tuple[str, ...]          # in the order they appear in the approved body
    named: bool                          # approved with named (true) or numbered (false) parameters
    header: str | None                   # None, IMAGE or VIDEO
    coupon_button_index: int | None
    stop_button_index: int

    @property
    def needs_coupon(self) -> bool:
        return self.coupon_button_index is not None or COUPON_PARAMETER in self.parameters

    @property
    def typed_parameters(self) -> list[str]:
        return [p for p in self.parameters if p != COUPON_PARAMETER]

    def validate(self, coupon: str | None, values: dict[str, str], header_url: str | None) -> None:
        if self.needs_coupon and not coupon:
            raise CampaignContentError("this template needs a coupon code")
        if coupon and not self.needs_coupon:
            raise CampaignContentError("this template does not use a coupon code")
        if coupon and not re.fullmatch(rf"[A-Za-z0-9]{{1,{MAX_COUPON_LENGTH}}}", coupon):
            raise CampaignContentError(f"the coupon code must be 1 to {MAX_COUPON_LENGTH} letters and digits")
        expected = set(self.typed_parameters)
        if set(values) != expected:
            raise CampaignContentError(f"template values must be exactly: {', '.join(sorted(expected)) or 'none'}")
        for name, value in values.items():
            # Meta refuses line breaks, tabs and runs of spaces inside a parameter.
            if not value.strip() or len(value) > 200 or re.search(r"[\r\n\t]| {5,}", value):
                raise CampaignContentError(f"{name}: 1 to 200 characters on one line")
        if self.header and not header_url:
            raise CampaignContentError(f"this template needs a header {self.header.lower()} link")
        if header_url and not self.header:
            raise CampaignContentError("this template has no header image or video")
        if header_url and not re.fullmatch(r"https://[^\s/]+/\S+", header_url):
            raise CampaignContentError("the header link must be a public https:// address")

    def _value(self, name: str, coupon: str | None, values: dict[str, str]) -> str:
        return coupon if name == COUPON_PARAMETER else values[name]

    def preview(self, coupon: str | None, values: dict[str, str]) -> str:
        return PLACEHOLDER.sub(lambda m: self._value(m.group(1), coupon, values), self.body_text)

    def components(self, coupon: str | None, values: dict[str, str], header_url: str | None) -> list[dict]:
        """Template components in the shape Meta's send API expects."""
        result = []
        if self.header:
            kind = self.header.lower()
            result.append({"type": "header", "parameters": [{"type": kind, kind: {"link": header_url}}]})
        if self.parameters:
            body = []
            for name in self.parameters:
                entry = {"type": "text", "text": self._value(name, coupon, values)}
                if self.named:
                    entry["parameter_name"] = name
                body.append(entry)
            result.append({"type": "body", "parameters": body})
        buttons = [(self.stop_button_index, "quick_reply", {"type": "payload", "payload": STOP_OFFERS_PAYLOAD})]
        if self.coupon_button_index is not None:
            buttons.append((self.coupon_button_index, "copy_code", {"type": "coupon_code", "coupon_code": coupon}))
        for index, sub_type, parameter in sorted(buttons, key=lambda b: b[0]):
            result.append({"type": "button", "sub_type": sub_type, "index": index, "parameters": [parameter]})
        return result


def _index(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= 9


def _parse(raw: dict) -> CampaignTemplate:
    name, language = raw.get("name"), raw.get("language")
    if not name or not language or not raw.get("body_text"):
        raise CampaignTemplateError("every campaign template needs name, language and body_text")
    where = f"{name}/{language}"
    parameters = tuple(raw.get("body_parameters", []))
    if len(set(parameters)) != len(parameters):
        raise CampaignTemplateError(f"{where}: a body parameter is listed twice")
    if set(PLACEHOLDER.findall(raw["body_text"])) != set(parameters):
        raise CampaignTemplateError(f"{where}: body_parameters must match the {{{{placeholders}}}} in body_text")
    header = raw.get("header")
    if header not in (None, "IMAGE", "VIDEO"):
        raise CampaignTemplateError(f"{where}: header must be IMAGE, VIDEO or null")
    stop, coupon = raw.get("stop_button_index"), raw.get("coupon_button_index")
    if not _index(stop):
        raise CampaignTemplateError(f"{where}: stop_button_index is required (the 'Stop offers' button)")
    if coupon is not None and (not _index(coupon) or coupon == stop):
        raise CampaignTemplateError(f"{where}: coupon_button_index is not valid")
    return CampaignTemplate(name, language, raw["body_text"], parameters, bool(raw.get("named_parameters", True)),
                            header, coupon, stop)


class CampaignTemplates:
    source = "file"

    def __init__(self, templates: list[CampaignTemplate]):
        self._by_key = {(t.name, t.language): t for t in templates}
        if len(self._by_key) != len(templates):
            raise CampaignTemplateError("the same campaign template and language is listed twice")

    @classmethod
    def from_file(cls, path: str) -> "CampaignTemplates":
        file = Path(path)
        if not file.is_file():
            return cls([])
        return cls.from_dict(json.loads(file.read_text(encoding="utf-8")))

    @classmethod
    def from_dict(cls, data: dict) -> "CampaignTemplates":
        return cls([_parse(raw) for raw in data.get("templates", [])])

    def get(self, name: str, language: str) -> CampaignTemplate | None:
        return self._by_key.get((name, language))

    def all(self) -> list[CampaignTemplate]:
        return list(self._by_key.values())

    def unusable(self) -> list[dict]:
        return []