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
    assert [p["text"] for p in params] == ["A42", "48"]   # the approved template carries "mg/dL" itself
    assert service.components(service.get("VERY_HIGH", "DHA"), ALERT) == []
    assert service.get("VERY_HIGH", "PATIENT") is None


def test_glucose_value_keeps_decimals_without_a_unit():
    service = TemplateService.from_dict({"VERY_HIGH": {"DOCTOR": {
        "name": "high_doctor", "language": "en", "body_parameters": ["glucose_value"]}}}, "Asia/Kolkata")
    reading = SourceAlert("43", 100, "VERY_HIGH", ALERT.alert_created_at, glucose_value=312.5)
    assert service.components(service.get("VERY_HIGH", "DOCTOR"), reading)[0]["parameters"][0]["text"] == "312.5"


def test_value_the_alert_lacks_is_reported_and_never_sent_blank():
    service = TemplateService.from_dict({"LOW_L2": {"DOCTOR": {
        "name": "low_doctor", "language": "en",
        "body_parameters": ["glucose_value", "alert_time"]}}}, "Asia/Kolkata")
    spec = service.get("LOW_L2", "DOCTOR")
    no_reading = SourceAlert("44", 100, "LOW_L2", ALERT.alert_created_at, glucose_value=None)
    assert service.missing_values(spec, no_reading) == ["glucose_value"]
    assert service.missing_values(spec, ALERT) == []
    with pytest.raises(ValueError, match="glucose_value"):
        service.components(spec, no_reading)


@pytest.mark.parametrize("bad", [
    {"LOW_L2": {"PATIENT": {"name": "x", "language": "en", "body_parameters": ["date_of_birth"]}}},
    {"LOW_L2": {"PATIENT": {"name": "x", "language": "en", "button_url_parameter": "patient_name"}}},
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


def test_sos_template_gets_name_reading_threshold_and_time_in_order():
    service = TemplateService.from_dict({"LOW_L2": {"DOCTOR": {
        "name": "glixify_sos_alert", "language": "en",
        "body_parameters": ["patient_name", "glucose_value", "alert_threshold", "alert_time"]}}}, "Asia/Kolkata")
    sos = SourceAlert("45", 100, "LOW_L2", ALERT.alert_created_at, glucose_value=52.0,
                      alert_threshold=70.0, patient_name="Test Patient")
    params = service.components(service.get("LOW_L2", "DOCTOR"), sos)[0]["parameters"]
    assert [p["text"] for p in params] == ["Test Patient", "52", "70", "22 Dec 2026, 10:42 PM"]
    assert all("parameter_name" not in p for p in params)          # positional, as approved


def test_missing_name_or_threshold_is_reported_never_sent_blank():
    service = TemplateService.from_dict({"LOW_L2": {"DOCTOR": {
        "name": "glixify_sos_alert", "language": "en",
        "body_parameters": ["patient_name", "glucose_value", "alert_threshold", "alert_time"]}}}, "Asia/Kolkata")
    spec = service.get("LOW_L2", "DOCTOR")
    bare = SourceAlert("46", 100, "LOW_L2", ALERT.alert_created_at, glucose_value=52.0)
    assert service.missing_values(spec, bare) == ["patient_name", "alert_threshold"]
