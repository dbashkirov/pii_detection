import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from docker.pii_service.main import app


@pytest.fixture(scope="module")
def client(model_path):
    with pytest.MonkeyPatch.context() as environment:
        environment.setenv("PII_SPACY_MODEL_PATH", model_path)
        with TestClient(app) as client:
            yield client


def test_analyze_then_anonymize_preserves_surrounding_text(client):
    # pii-bench, domain/chat_001
    text = "слушай, этот Игорь Петров с соседнего отдела опять взял мой проект и выдал за свой на планерке"
    response = client.post("/analyze", json={"text": text})
    assert response.status_code == 200
    findings = response.json()
    assert [(e["entity_type"], e["start"], e["end"]) for e in findings] == [("NAME", 13, 25)]

    response = client.post("/anonymize", json={"text": text, "analyzer_results": findings})
    assert response.status_code == 200
    result = response.json()
    assert result["text"] == "слушай, этот <NAME> с соседнего отдела опять взял мой проект и выдал за свой на планерке"
    item, = result["items"]
    assert item["entity_type"] == "NAME"
    assert result["text"][item["start"]:item["end"]] == item["text"] == "<NAME>"


def test_text_without_pii_passes_through(client):
    # pii-bench, domain/chat_002
    text = "можешь помочь составить письмо для возврата денег? покупка оказалась браком"
    response = client.post("/analyze", json={"text": text})
    assert response.status_code == 200
    assert response.json() == []
    response = client.post("/anonymize", json={"text": text})
    assert response.status_code == 200
    assert response.json() == {"text": text, "items": []}


def test_python_detector_bounds_inference_and_preserves_global_offsets(client, monkeypatch):
    from docker.pii_service import main
    detector = main._detector
    lengths = []
    original = detector._analyzer.analyze
    def measured(**kwargs):
        lengths.append(len(kwargs["text"]))
        return original(**kwargs)
    monkeypatch.setattr(detector._analyzer, "analyze", measured)
    prefix = "Отчёт принят. " * 1200
    text = prefix + "Адрес для связи: test@example.org."
    hits = detector.analyze(text)
    assert len(lengths) >= 2 and max(lengths) <= 12000 + 2 * 1024
    assert [(r.start, r.end) for r in hits if r.entity_type == "EMAIL"] == [
        (text.index("test@example"), len(text)-1)]


def test_uri_password_keeps_token_policy_next_to_real_email(client):
    text = "postgresql://billing:P4ss+word@db.example/app contact: user@example.org"
    response = client.post("/analyze", json={"text": text, "entities": ["TOKEN", "EMAIL"]})
    assert response.status_code == 200
    assert sorted((r["entity_type"], text[r["start"]:r["end"]]) for r in response.json()) == [
        ("EMAIL", "user@example.org"), ("TOKEN", "P4ss+word"),
    ]


def credential_cases():
    fixture = Path(__file__).with_name("fixtures") / "credential_http_cases.json"
    for group, rows in json.loads(fixture.read_text(encoding="utf-8")).items():
        for kind, text, expected in rows:
            yield pytest.param(kind, text, expected, id=f"{group}-{kind}-{text[:30]}")


@pytest.mark.parametrize(("kind", "text", "expected"), list(credential_cases()))
def test_credential_spans_after_all_recognizers(client, kind, text, expected):
    response = client.post("/analyze", json={"text": text})
    assert response.status_code == 200
    hits = sorted((r["entity_type"], r["start"], r["end"]) for r in response.json()
                  if r["entity_type"] in {"TOKEN", "CVC"})
    assert hits == [(kind, text.index(value), text.index(value) + len(value)) for value in expected]


def test_analyzer_reports_each_contact_occurrence_at_its_own_offset(client):
    text = "a.b@example.ru, +7 914 123-45-67; a.b@example.ru, +7 914 123-45-67; xa.b@example.ru"
    response = client.post("/analyze", json={"text": text, "entities": ["EMAIL", "PHONE_NUMBER"]})
    assert response.status_code == 200
    assert sorted((e["start"], e["end"], e["entity_type"]) for e in response.json()) == [
        (0, 14, "EMAIL"), (16, 32, "PHONE_NUMBER"), (34, 48, "EMAIL"),
        (50, 66, "PHONE_NUMBER"), (68, 83, "EMAIL"),
    ]


@pytest.mark.parametrize("endpoint", ["/analyze", "/anonymize"])
def test_russian_language_alias_matches_english_key(client, endpoint):
    # Omit analyzer_results so both endpoints actually run recognition.
    text = "Звонил Петров Иван Сергеевич"
    english = client.post(endpoint, json={"text": text, "language": "en"})
    assert english.status_code == 200
    russian = client.post(endpoint, json={"text": text, "language": "ru"})
    assert russian.status_code == 200
    assert russian.json() == english.json()


@pytest.mark.parametrize(("surface", "kind", "phrase"), [
    ("Игорь Петров", "NAME", "слушай, этот Игорь Петров с соседнего отдела опять взял мой проект"),
    ("+7 914 123-45-67", "PHONE_NUMBER", "Телефон: +7 914 123-45-67, запиши."),
    ("mail@example.org", "EMAIL", "Ответьте на mail@example.org), затем проверьте почту."),
    ("eyJ" + "A" * 90 + ".eyJbbb.ccc", "TOKEN", "Ключ: " + "eyJ" + "A" * 90 + ".eyJbbb.ccc, конец."),
])
def test_real_entities_across_windows(client, monkeypatch, surface, kind, phrase):
    text = "Задача выполнена. " * 8 + phrase + " Ждём." * 28
    expected = client.post("/analyze", json={"text": text})
    assert expected.status_code == 200
    start = text.index(surface)
    spans = {(r["entity_type"], r["start"], r["end"]) for r in expected.json()}
    assert (kind, start, start + len(surface)) in spans
    limits = app.state.processing
    monkeypatch.setattr(limits, "overlap", 64)
    splits = (range(start, start + len(surface) + 1) if kind == "NAME"
              else (start, start + len(surface) // 2, start + len(surface) - 1))
    for split in splits:
        monkeypatch.setattr(limits, "window", split)
        response = client.post("/analyze", json={"text": text})
        assert response.status_code == 200
        actual = [(r["entity_type"], r["start"], r["end"]) for r in response.json()]
        assert len(actual) == len(spans) and set(actual) == spans
        masked = client.post("/anonymize", json={"text": text, "analyzer_results": response.json()})
        assert masked.status_code == 200
        assert masked.json()["text"] == text[:start] + f"<{kind}>" + text[start + len(surface):]


@pytest.mark.parametrize("length", [126, 127, 128, 129])
def test_token_at_unbroken_fragment_limit(client, monkeypatch, length):
    limits = app.state.processing
    monkeypatch.setattr(limits, "window", 128)
    monkeypatch.setattr(limits, "overlap", 32)
    token = "eyJ" + "A" * (length - len("eyJ.eyJbbb.ccc")) + ".eyJbbb.ccc"
    text = "До " + token + ", конец"
    response = client.post("/anonymize", json={"text": text})
    assert response.status_code == 200
    assert response.json()["text"] == "До <TOKEN>, конец"


def test_sdk_and_http_find_email_in_long_text_without_spaces(client):
    from docker.pii_service import main
    prefix = "x;" * 5998
    email = "mail@example.org"
    text = prefix + email + ";y" * 9000
    expected = [(11996, 12012)]
    response = client.post("/analyze", json={"text": text})
    assert response.status_code == 200
    assert [(r["start"], r["end"]) for r in response.json() if r["entity_type"] == "EMAIL"] == expected
    assert [(r.start, r.end) for r in main._detector.analyze(text) if r.entity_type == "EMAIL"] == expected
