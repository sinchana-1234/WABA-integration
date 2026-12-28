"""Template selection per (alert level, recipient role) and the values placed in it.

Templates come from a JSON file so names, languages and parameters can change after
Meta approval without code changes. Only the values listed in PARAMETER_SOURCES can
be placed in a message; anything more identifying needs a code change and approval.
patient_name identifies the patient: use it only in templates approved for it. Messages to
the doctor and DHA are sent only with the patient's disclosure consent, and the name is
never allowed in a button URL.
"""
import json
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo

from app.domain import Role
from app.integrations.alert_source import SourceAlert

PARAMETER_SOURCES = {"alert_reference", "alert_time", "glucose_value", "alert_threshold", "patient_name"}


@dataclass(frozen=True)
class BodyParameter:
    source: str
    name: str | None  # set for templates approved with named parameters


@dataclass(frozen=True)
class TemplateSpec:
    name: str
    language: str
    body_parameters: tuple[BodyParameter, ...]
    button_url_parameter: str | None


class TemplateConfigError(ValueError):
    pass


def _parse_spec(level: str, role: str, raw: dict) -> TemplateSpec:
    where = f"{level}/{role}"
    if not raw.get("name") or not raw.get("language"):
        raise TemplateConfigError(f"{where}: 'name' and 'language' are required")
    params = []
    for item in raw.get("body_parameters", []):
        item = {"source": item} if isinstance(item, str) else item
        if item.get("source") not in PARAMETER_SOURCES:
            raise TemplateConfigError(f"{where}: unknown parameter source {item.get('source')!r}")
        params.append(BodyParameter(item["source"], item.get("name")))
    named = {p.name is not None for p in params}
    if len(named) > 1:
        raise TemplateConfigError(f"{where}: use either all named or all positional parameters")
    button = raw.get("button_url_parameter")
    if button is not None and button not in PARAMETER_SOURCES:
        raise TemplateConfigError(f"{where}: unknown button parameter source {button!r}")
    if button == "patient_name":
        raise TemplateConfigError(f"{where}: patient_name is not allowed in a button URL")
    return TemplateSpec(raw["name"], raw["language"], tuple(params), button)


class TemplateService:
    def __init__(self, specs: dict[tuple[str, str], TemplateSpec], display_timezone: str):
        self._specs = specs
        self._tz = ZoneInfo(display_timezone)

    @classmethod
    def from_file(cls, path: str, display_timezone: str) -> "TemplateService":
        file = Path(path)
        if not file.is_file():
            return cls({}, display_timezone)  # no templates yet: every job is skipped with a reason
        return cls.from_dict(json.loads(file.read_text(encoding="utf-8")), display_timezone)

    @classmethod
    def from_dict(cls, data: dict, display_timezone: str) -> "TemplateService":
        roles = {r.value for r in Role}
        specs = {}
        for level, by_role in data.items():
            if level.startswith("_"):  # allows "_comment" keys in the file
                continue
            for role, raw in by_role.items():
                if role not in roles:
                    raise TemplateConfigError(f"{level}: unknown role {role!r}")
                specs[(level, role)] = _parse_spec(level, role, raw)
        return cls(specs, display_timezone)

    def get(self, level: str, role: str) -> TemplateSpec | None:
        return self._specs.get((level, role))

    def _value(self, source: str, alert: SourceAlert) -> str | None:
        """The text for one parameter, or None if the alert does not have that value."""
        if source == "alert_reference":
            return f"A{alert.source_alert_id}"
        if source == "alert_time":
            return alert.alert_created_at.astimezone(self._tz).strftime("%d %b %Y, %I:%M %p")
        if source == "glucose_value":
            # The number only: approved templates carry the unit (mg/dL) in their fixed text.
            return None if alert.glucose_value is None else f"{alert.glucose_value:g}"
        if source == "alert_threshold":
            return None if alert.alert_threshold is None else f"{alert.alert_threshold:g}"
        if source == "patient_name":
            return alert.patient_name or None
        raise TemplateConfigError(source)

    def missing_values(self, spec: TemplateSpec, alert: SourceAlert) -> list[str]:
        """Parameter sources the template needs but the alert lacks. A message is never sent
        with a blank parameter: Meta rejects it, or it reaches the recipient incomplete."""
        sources = [p.source for p in spec.body_parameters]
        if spec.button_url_parameter:
            sources.append(spec.button_url_parameter)
        return [source for source in sources if self._value(source, alert) is None]

    def components(self, spec: TemplateSpec, alert: SourceAlert) -> list[dict]:
        """Template components in the shape Meta's send API expects."""
        if missing := self.missing_values(spec, alert):
            raise ValueError(f"{spec.name}: alert has no value for {', '.join(missing)}")
        components = []
        if spec.body_parameters:
            parameters = []
            for p in spec.body_parameters:
                entry = {"type": "text", "text": self._value(p.source, alert)}
                if p.name:
                    entry["parameter_name"] = p.name
                parameters.append(entry)
            components.append({"type": "body", "parameters": parameters})
        if spec.button_url_parameter:
            components.append({
                "type": "button", "sub_type": "url", "index": "0",
                "parameters": [{"type": "text", "text": self._value(spec.button_url_parameter, alert)}],
            })
        return components
