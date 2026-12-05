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
