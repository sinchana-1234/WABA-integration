from datetime import UTC, datetime

import pytest

from app.integrations.alert_source import SourceAlert
from app.services.phone import phone_hash, to_whatsapp_digits
from app.services.template_service import TemplateConfigError, TemplateService


@pytest.mark.parametrize("raw,expected", [
    ("+919800000100", "919800000100"),
    ("+91 98000-00100", "919800000100"),
    ("+12025550123", "12025550123"),
    ("9800000100", None),         # no country code: ambiguous, not sent
    ("+0123456789", None),
    ("", None),
    (None, None),
])
def test_phone_normalisation(raw, expected):
    assert to_whatsapp_digits(raw) == expected


def test_phone_hash_is_keyed():
    assert phone_hash("919800000100", "a") != phone_hash("919800000100", "b")


ALERT = SourceAlert("42", 100, "LOW_L2", datetime(2026, 12, 22, 17, 12, tzinfo=UTC), glucose_value=48.0)


def test_named_parameters_and_button():
    service = TemplateService.from_dict({"LOW_L2": {"PATIENT": {
        "name": "low_patient", "language": "en",
        "body_parameters": [{"source": "alert_time", "name": "reading_time"}],
        "button_url_parameter": "alert_reference"}}}, "Asia/Kolkata")
    components = service.components(service.get("LOW_L2", "PATIENT"), ALERT)
    assert components[0]["parameters"] == [
        {"type": "text", "text": "22 Dec 2026, 10:42 PM", "parameter_name": "reading_time"}]
    assert components[1]["parameters"][0]["text"] == "A42"


def test_positional_parameters_and_no_parameters():
    service = TemplateService.from_dict({"VERY_HIGH": {
        "DOCTOR": {"name": "high_doctor", "language": "en", "body_parameters": ["alert_reference", "glucose_value"]},
        "DHA": {"name": "high_dha", "language": "en"}}}, "Asia/Kolkata")
    params = service.components(service.get("VERY_HIGH", "DOCTOR"), ALERT)[0]["parameters"]
    assert [p["text"] for p in params] == ["A42", "48 mg/dL"]
    assert service.components(service.get("VERY_HIGH", "DHA"), ALERT) == []
    assert service.get("VERY_HIGH", "PATIENT") is None


@pytest.mark.parametrize("bad", [
    {"LOW_L2": {"PATIENT": {"name": "x", "language": "en", "body_parameters": ["patient_name"]}}},
    {"LOW_L2": {"NURSE": {"name": "x", "language": "en"}}},
    {"LOW_L2": {"PATIENT": {"language": "en"}}},
    {"LOW_L2": {"PATIENT": {"name": "x", "language": "en",
                            "body_parameters": [{"source": "alert_time", "name": "t"}, "alert_reference"]}}},
])
def test_invalid_template_configuration_is_rejected(bad):
    with pytest.raises(TemplateConfigError):
        TemplateService.from_dict(bad, "Asia/Kolkata")


def test_missing_templates_file_means_no_templates(tmp_path):
    service = TemplateService.from_file(str(tmp_path / "absent.json"), "Asia/Kolkata")
    assert service.get("LOW_L2", "PATIENT") is None
