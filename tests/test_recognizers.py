import pytest

from pii_detector.recognizers.detectors import CvcRecognizer
from pii_detector.recognizers.token import TokenRecognizer


# Positive cases from PR #9 (test_recognizers.py).
@pytest.mark.parametrize(("recognizer", "kind", "text", "expected"), [
    (CvcRecognizer(), "CVC", "CVC 123", ["123"]),
    (CvcRecognizer(), "CVC", "CVV2: 456", ["456"]),
    (CvcRecognizer(), "CVC", "Кабинет 123", []),
    (TokenRecognizer(), "TOKEN", "Код из СМС 4829, никому не сообщайте", ["4829"]),
    (TokenRecognizer(), "TOKEN", "api key: AbCdEf1234567890GhIjKlMnOpQrSt", ["AbCdEf1234567890GhIjKlMnOpQrSt"]),
])
def test_recognizer_returns_expected_values(recognizer, kind, text, expected):
    results = recognizer.analyze(text, [kind])
    assert [(r.entity_type, text[r.start:r.end]) for r in results] == [(kind, value) for value in expected]


DIGEST = "a3715fa7ad8387941ab697259bd2881d68931657247a41984f90fae6d11c62bf"
COMMIT = "3ceab7d4e1f0a9b8c7d6e5f4a3b2c1d0e9f8a7b6"


@pytest.mark.parametrize(("text", "expected"), [
    (f"Почему не стартует ghcr.io/berriai/litellm@sha256:{DIGEST} после коммита {COMMIT}?", []),
    (f"MD5:{DIGEST[:32].upper()}", []),
    (f"digest образа: {DIGEST}", []),
    (f"{DIGEST} (хэш файла)", []),
    (DIGEST, [DIGEST]),
    (f"digest: {DIGEST[:-1]}", [DIGEST[:-1]]),
    (f"shared secret {DIGEST}", [DIGEST]),
    (f"Секрет для подписи HMAC-SHA256: {DIGEST}", [DIGEST]),
    (f"token: sha256:{DIGEST}", [DIGEST]),
    (f"key: md5:{DIGEST[:32]}", [DIGEST[:32]]),
    (f"Bearer sha256:{DIGEST}", [DIGEST]),
    (f"Пароль: sha256:{DIGEST}", [DIGEST]),
    (f"Токен доступа к реестру, sha256: {DIGEST}", [DIGEST]),
    (f"api key = sha512:{DIGEST * 2}", [DIGEST * 2]),
    (f"После смены ключа API: sha256:{DIGEST}", []),
    (f"Проверили токен. digest образа: {DIGEST}", []),
    (f"Обнови токен для ghcr.io/acme/api@sha256:{DIGEST}", []),
    (f"password hash: {DIGEST}", []),
    (f"api key: {DIGEST} (hash)", [DIGEST]),
    (f"commitment: {DIGEST}", [DIGEST]),
    (f"digest прошёл проверку; значение: {DIGEST}", [DIGEST]),
])
def test_token_distinguishes_labelled_hashes_from_secrets(text, expected):
    results = TokenRecognizer().analyze(text, ["TOKEN"])
    assert [text[r.start:r.end] for r in results] == expected


# Exactly 16 characters: the context-sensitive entropy rule can detect this
# synthetic value, while the context-free rule requires at least 32.
SHORT = "K8sN5dR2vQ9mX4pL"


@pytest.mark.parametrize(("text", "expected"), [
    (f"Документация API, сборка {SHORT}", []),
    (f"OPENAPI_VERSION = {SHORT}", []),
    (f"capital: {SHORT}", []),
    ("https://api.example.test/v1/users", []),
    (f"ghcr.io/acme/api@sha256:{DIGEST}", []),
    (f"curl --user 'api:{SHORT}'", [SHORT]),
    (f"https://api:{SHORT}@mail.example.test", [SHORT]),
    ("https://api:8080/v1/status", []),
    (f'{{"API": "{SHORT}"}}', [SHORT]),
    (f"?api={SHORT}&page=2", [SHORT]),
    ("?api=TXlTeW50aGV0aWNLZXk=&page=2", ["TXlTeW50aGV0aWNLZXk="]),
    (f"X-API-Key: {SHORT}", [SHORT]),
    (f"API-ключ: {SHORT}", [SHORT]),
    (f"Authorization: Bearer {SHORT}", [SHORT]),
    ('api = "v2"', []),
    (f"api={SHORT}; sha256:{DIGEST}", [SHORT]),
])
def test_api_context_applies_to_the_credential_value(text, expected):
    results = TokenRecognizer().analyze(text, ["TOKEN"])
    assert [text[r.start:r.end] for r in results] == expected
