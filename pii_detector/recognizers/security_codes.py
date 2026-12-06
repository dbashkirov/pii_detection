"""Local evidence for a numeric credential. Offsets always refer to the original text."""
import re

_NUMBER = re.compile(r"\b[0-9]{3,8}\b")
_JOIN = r"""["']?[ \t]*(?:(?:[:=—–-]|\bis\b)[ \t]*)?["']?"""
_PURPOSE = r"(?:подтверждени[ея]|верификации|активации|входа|доступа|авторизации|сброса|восстановления)"
# Optional object of a purpose, e.g. «доступа к сейфу» or «для смены тарифа».
_OBJECT = r"(?: (?:для|к|в|от) [а-яё-]+(?: [а-яё-]+)?| (?:аккаунта|номера|операции|оплаты|заявки))?"
_CHANNEL = r"(?:смс|sms)"
_OTP = (
    r"(?:otp|totp|2fa(?:[ -](?:code|код))?|(?:pin|пин)(?:[ -]?(?:code|код))?|passcode|"
    r"(?:verification|one[ -]time|login|authentication|sms) code|"
    r"(?:одноразовый|разовый|проверочный) (?:код|пароль)|"
    rf"код(?:ом)? (?:из {_CHANNEL}|(?:для )?{_PURPOSE}{_OBJECT})|"
    rf"{_CHANNEL}(?:[ -]код| с кодом)|(?:приш[её]л|прислали|получил[аи]?) код|"
    r"не (?:сообщайте|говорите|передавайте) (?:[а-яё-]{1,20} ){0,2}код|"
    rf"{_PURPOSE}{_OBJECT}[,:]? (?:код|введите)|"
    r"(?:пароль|password)(?: (?:от |для )?(?:wi[ -]?fi|(?:гостевой )?сети))?)"
)
_OTP_LEFT = re.compile(rf"\b{_OTP}\b{_JOIN}\Z", re.I)
_OTP_RIGHT = re.compile(rf"[ \t]+(?:[—–-] |is |as )?(?:(?:ваш|мой|your|my) )?{_OTP}\b", re.I)
_SMS = re.compile(r"(?:\A|\n)@[a-z0-9.-]+\.[a-z]{2,} #(?P<value>[0-9]{4,8})(?: @[a-z0-9.-]+\.[a-z]{2,})?[ \t]*\r?\n?\Z", re.I)
_UNIT = re.compile(r"[ \t]*(?:₽|%|(?:руб\w*|год\w*|секунд\w*|мс|ms|seconds?|years?)\b)", re.I)

_CARD_LABEL = r"(?:cv[vcс]2?|цв[сц]|кв[вс]|св[сц]|(?:card )?security code(?: on the (?:front|back) of (?:the|your) card)?|код безопасности(?: карты)?|код карты)"
_CARD = re.compile(r"\b(?:карт(?:а|ы|у|е|ой)|card)\b", re.I)
_SIDE = r"(?:на обороте|с оборота|сзади|на обратной стороне|с обратной стороны)"
_CARD_DESCRIPTION = re.compile(
    rf"\b(?:{_SIDE} карты|(?:тр[её]хзначный код|три цифры) {_SIDE})\b", re.I
)
_CARD_LABEL_RE = re.compile(rf"\b{_CARD_LABEL}\b", re.I)
_CARD_DIRECT = re.compile(rf"\b{_CARD_LABEL}(?:[ -]код)?(?: (?:был|правильный))?{_JOIN}\Z", re.I)
_CARD_REVERSE = re.compile(rf"[ \t]+(?:is |[—–-] )?(?:(?:мой|my) )?{_CARD_LABEL}\b", re.I)
# A speaker can identify a value immediately afterwards («код 789? Я ввожу CVC»).
_CARD_CLARIFICATION = re.compile(
    rf"[?.!,]?[ \t]+(?:я )?(?:точно )?(?:вв[её]л[аи]?|ввожу) "
    rf"(?:(?:верный|правильный) )?{_CARD_LABEL}\b", re.I
)
# A demonstrative can resume a previously named value («CVC? Вот 012»).
_HANDOFF = re.compile(rf"\b(?:вот|это|мой|код|подождите(?: секунду)?){_JOIN}\Z", re.I)
_SIDE_END = re.compile(rf"\b{_SIDE}(?: карты)?{_JOIN}\Z", re.I)
_CONFIRM_CARD = re.compile(rf"\bкод подтверждения{_JOIN}\Z", re.I)


def numeric_values(text: str, kind: str):
    """Match the value at a label, or at an explicit reference back to one."""
    if kind == "TOKEN":
        for sms in _SMS.finditer(text):
            yield sms.span("value")
    for number in _NUMBER.finditer(text):
        start, end = number.span()
        length = end - start
        if (kind == "TOKEN" and length < 4) or (kind == "CVC" and length > 4):
            continue
        left = text[max(0, start - 100):start]
        right = text[end:end + 64]
        if _UNIT.match(right):
            continue
        if kind == "TOKEN":
            if _OTP_LEFT.search(left) or _OTP_RIGHT.match(right):
                yield start, end
            continue
        if _CARD_DIRECT.search(left) or _CARD_REVERSE.match(right):
            yield start, end
            continue
        # The previous number ends the scope of a reference. Card descriptions
        # can still follow a masked PAN («карта …1111, на обратной стороне 654»).
        scope = re.split(r"[\d\n]", left)[-1]
        if _SIDE_END.search(left) and (_CARD.search(left) or _CARD_DESCRIPTION.search(left)):
            yield start, end
        elif _HANDOFF.search(left) and (_CARD_LABEL_RE.search(scope) or _CARD_DESCRIPTION.search(scope)):
            yield start, end
        elif _HANDOFF.search(left) and _CARD_CLARIFICATION.match(right):
            yield start, end
        elif length == 3 and _CONFIRM_CARD.search(left) and _CARD.search(left):
            yield start, end

