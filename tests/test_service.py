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


@pytest.mark.parametrize("endpoint", ["/analyze", "/anonymize"])
def test_russian_language_alias_matches_english_key(client, endpoint):
    # Omit analyzer_results so both endpoints actually run recognition.
    text = "Звонил Петров Иван Сергеевич"
    english = client.post(endpoint, json={"text": text, "language": "en"})
    assert english.status_code == 200
    russian = client.post(endpoint, json={"text": text, "language": "ru"})
    assert russian.status_code == 200
    assert russian.json() == english.json()
