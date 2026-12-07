"""One finding per credential value, including adjacent ordinary numbers."""
import pytest

from pii_detector.recognizers.detectors import CvcRecognizer
from pii_detector.recognizers.token import TokenRecognizer


@pytest.mark.parametrize(("text", "expected"), [
    ("Подтверждение заявки, код 009481.", ["009481"]),
    ("Не передавайте посторонним этот код: 000871.", ["000871"]),
    ("Никому не сообщайте номер заказа 480021.", []),
    ("Никому не сообщайте код: 082793. Сумма 4800 руб.", ["082793"]),
    (r'password = "example\"private"', [r'example\"private']),
    ('token="${SERVICE_TOKEN_2026_INTERNAL_CONFIGURATION}"', []),
    ("OTP: 0427, сумма 1500 руб. Ошибка 5084.", ["0427"]),
    ("PIN-код: 0784. Пинг 1500 мс.", ["0784"]),
    ("Код для входа в приложение: 007203.", ["007203"]),
    ("Для подтверждения оплаты введите 910473.", ["910473"]),
    ("Your verification code is 004289. Ticket 8921.", ["004289"]),
    ("Order status\n@example.org #004812", ["004812"]),
    ("Код подтверждения действителен ещё 1200 секунд.", []),
    ("Пароль от Wi-Fi: 00123456.", ["00123456"]),
    ('api_key = "monthly_revenue_configuration_value"', ["monthly_revenue_configuration_value"]),
    ('api_key = os.getenv("APPLICATION_API_CREDENTIAL_NAME")', []),
    ("https://client:AbCd12-XY@test.example/path", ["AbCd12-XY"]),
    ("from openpyxl.worksheet.datavalidation import DataValidation", []),
    ("Мы заменили пароль. Сборка K8sN5dR2vQ9mX4pL готова.", []),
    ("Параметр APPLICATION_FEATURE_CONFIGURATION меняет таймаут.", []),
    ("Идентификатор сборки build-configurationvalidation", []),
])
def test_token_value(text, expected):
    hits = TokenRecognizer().analyze(text, ["TOKEN"])
    assert [text[r.start:r.end] for r in hits] == expected


@pytest.mark.parametrize(("text", "expected"), [
    ("2FA: 183245. Ticket 506234.", ["183245"]),
    ("2FA rollout scheduled for 2026", []),
    ("from inventory.CustomerBillingConfigurationProvider import read", []),
    ("set monthlyRevenueRecognitionPipelineConfiguration", []),
    ("token: monthlyRevenueRecognitionPipelineConfiguration", ["monthlyRevenueRecognitionPipelineConfiguration"]),
])
def test_credential_label_and_unlabelled_identifiers(text, expected):
    hits = TokenRecognizer().analyze(text, ["TOKEN"])
    assert [text[r.start:r.end] for r in hits] == expected


@pytest.mark.parametrize(("text", "expected"), [
    ("Оборот компании за 2025 год вырос на 12%.", []),
    ("Три цифры после запятой: 0,125.", []),
    ("Security code on the front of your card is 0317.", ["0317"]),
    ("При привязке карты не приняли код 753. Я ввёл верный CVC.", ["753"]),
    ("При привязке карты возник код 503. Попросили ввести CVC заново.", []),
    ("HTTP 403. CVV: 073. Отель, номер 317.", ["073"]),
    ("Card security code: 0031. Invoice 419.", ["0031"]),
    ("Карта заканчивается на 9012, на обратной стороне 654.", ["654"]),
    ("Просят трёхзначный код с обратной стороны: 902", ["902"]),
    ("CVC? Вот 028.", ["028"]),
])
def test_card_verification_value(text, expected):
    hits = CvcRecognizer().analyze(text, ["CVC"])
    assert [text[r.start:r.end] for r in hits] == expected

