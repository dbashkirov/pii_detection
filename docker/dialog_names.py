"""Russian personal names with dictionary agreement and reversible case forms."""
import hashlib
import heapq
import hmac
import itertools
import os
import re
import secrets
import sys
import sqlite3
import threading
from dataclasses import dataclass
from functools import lru_cache

import pymorphy3
from pymorphy3.units import DictionaryAnalyzer


CASES = ("nomn", "gent", "datv", "accs", "ablt", "loct")
S, N, P = "Surn", "Name", "Patr"
ORDERS = ((S, N, P), (N, P, S), (N, S), (S, N), (N, P), (N,), (S,))
WORD = r"[А-Яа-яЁё]+(?:-[А-Яа-яЁё]+)?"
MALE = (
    "Александр Алексей Андрей Антон Арсений Артём Артур Богдан Борис Вадим Валентин Валерий Василий "
    "Виктор Виталий Владимир Владислав Всеволод Вячеслав Геннадий Георгий Герман Глеб Григорий "
    "Давид Даниил Денис Дмитрий Евгений Егор Захар Иван Игорь Илья Кирилл Константин Кузьма "
    "Леонид Марат Матвей Михаил Назар Никита Николай Олег Павел Пётр Платон Ростислав Руслан Савва "
    "Савелий Семён Сергей Станислав Степан Тарас Тимофей Тимур Фёдор Филипп Юрий Яков Ян Ярослав "
).split()
FEMALE = (
    "Агния Аделина Алёна Алина Алиса Алла Анастасия Ангелина Анна Антонина Арина Варвара Василиса "
    "Галина Дарья Диана Екатерина Елена Елизавета Есения Жанна Зинаида Зоя Инга Инна Ирина Карина "
    "Кира Клавдия Кристина Ксения Лариса Лидия Людмила Марина Мария Милана Наталия Наталья Нина "
    "Оксана Олеся Ольга Полина Раиса Регина Римма Светлана Софья Таисия Тамара Татьяна Ульяна Элина "
    "Юлия "
).split()
SURNAMES = (
    "Тарасов/Тарасова Беляев/Беляева Ларионов/Ларионова Никитин/Никитина Осипов/Осипова "
    "Прохоров/Прохорова Рябов/Рябова Савин/Савина Устинов/Устинова Харитонов/Харитонова "
    "Сафонов/Сафонова Родионов/Родионова Баранов/Баранова Борисов/Борисова Васильев/Васильева "
    "Голубев/Голубева Гордеев/Гордеева Гусев/Гусева Давыдов/Давыдова Данилов/Данилова "
    "Денисов/Денисова Дмитриев/Дмитриева Дорофеев/Дорофеева Елисеев/Елисеева Ермаков/Ермакова "
    "Ершов/Ершова Жданов/Жданова Захаров/Захарова Зиновьев/Зиновьева Игнатов/Игнатова Ильин/Ильина "
    "Исаев/Исаева Калинин/Калинина Карпов/Карпова Ковалёв/Ковалёва Колесников/Колесникова "
    "Комаров/Комарова Королёв/Королёва Крылов/Крылова Кузнецов/Кузнецова Лазарев/Лазарева "
    "Лебедев/Лебедева Леонов/Леонова Лукин/Лукина Макаров/Макарова Малышев/Малышева Марков/Маркова "
    "Маслов/Маслова Матвеев/Матвеева Мельников/Мельникова Миронов/Миронова Назаров/Назарова "
    "Наумов/Наумова Николаев/Николаева Новиков/Новикова Орлов/Орлова Павлов/Павлова Панин/Панина "
    "Панов/Панова Пахомов/Пахомова Платонов/Платонова Поляков/Полякова Попов/Попова "
    "Потапов/Потапова Рудаков/Рудакова Рыбаков/Рыбакова Рябинин/Рябинина Самойлов/Самойлова "
    "Семёнов/Семёнова Сергеев/Сергеева Серов/Серова Синицын/Синицына Смирнов/Смирнова "
    "Соловьёв/Соловьёва Степанов/Степанова Терентьев/Терентьева Трофимов/Трофимова Фадеев/Фадеева "
    "Фёдоров/Фёдорова Филиппов/Филиппова Фомин/Фомина Чернов/Чернова Шестаков/Шестакова "
    "Щербаков/Щербакова Яковлев/Яковлева "
).split()
PATRONYMICS = (
    "Александрович/Александровна Алексеевич/Алексеевна Андреевич/Андреевна Антонович/Антоновна "
    "Аркадьевич/Аркадьевна Артемьевич/Артемьевна Борисович/Борисовна Вадимович/Вадимовна "
    "Валентинович/Валентиновна Валерьевич/Валерьевна Васильевич/Васильевна Викторович/Викторовна "
    "Витальевич/Витальевна Владимирович/Владимировна Владиславович/Владиславовна "
    "Вячеславович/Вячеславовна Геннадьевич/Геннадьевна Георгиевич/Георгиевна Глебович/Глебовна "
    "Григорьевич/Григорьевна Денисович/Денисовна Дмитриевич/Дмитриевна Евгеньевич/Евгеньевна "
    "Егорович/Егоровна Иванович/Ивановна Игоревич/Игоревна Кириллович/Кирилловна "
    "Константинович/Константиновна Леонидович/Леонидовна Максимович/Максимовна Матвеевич/Матвеевна "
    "Михайлович/Михайловна Николаевич/Николаевна Олегович/Олеговна Павлович/Павловна "
    "Петрович/Петровна Романович/Романовна Русланович/Руслановна Семёнович/Семёновна "
    "Сергеевич/Сергеевна Станиславович/Станиславовна Степанович/Степановна Тимофеевич/Тимофеевна "
    "Тимурович/Тимуровна Фёдорович/Фёдоровна Филиппович/Филипповна Юрьевич/Юрьевна "
    "Яковлевич/Яковлевна "
).split()
BANK = {
    gender: {N: given, S: [w.split("/")[i] for w in SURNAMES], P: [w.split("/")[i] for w in PATRONYMICS]}
    for i, (gender, given) in enumerate((("masc", MALE), ("femn", FEMALE)))
}
if os.getenv("LITELLM_MASTER_KEY"):
    _secret = hmac.digest(os.environ["LITELLM_MASTER_KEY"].encode(), b"pii-dialog/name-bank/v1", "sha256")
else:
    _secret = secrets.token_bytes(32)
_numbered = re.compile(r"<([A-Z][A-Z_0-9]*)_[0-9]+>")


def scope_seed(namespace):
    return hashlib.blake2b(namespace, key=_secret, digest_size=16).digest()


def contains_bound_marker(text, tokens):
    for match in _numbered.finditer(text):
        label = match[0]
        if label in tokens or (tokens.names and label.replace("<PU_", "<PN_", 1) in tokens.names.reverse):
            return True
    return False


def replacements(text, tokens):
    numbered = ((m.start(), m.end(), m[1], tokens[m[0]]) for m in _numbered.finditer(text) if m[0] in tokens)
    book = getattr(tokens, "names", None)
    if book is None or not book.reverse:
        yield from numbered
        return
    natural = ((start, stop, "NAME", value) for start, stop, value in book.matches(text))
    yield from heapq.merge(numbered, natural)


@lru_cache(maxsize=1)
def _morph():
    return pymorphy3.MorphAnalyzer()


def _analyses(word):
    # A guessed suffix or an abbreviation alone is insufficient evidence.
    return [p for p in _morph().parse(word)
            if len(p.methods_stack) == 1 and isinstance(p.methods_stack[0][0], DictionaryAnalyzer)
            and p.tag.number == "sing" and p.tag.case in CASES and p.tag.grammemes.intersection((S, N, P))]


def _paradigm(parse):
    result = []
    for case in CASES:
        word = parse.inflect({case, "sing"})
        if word is None:
            return None
        result.append(word.word.capitalize())
    return tuple(result)


@lru_cache(maxsize=None)
def bank_forms(gender, role, word):
    for p in _analyses(word):
        if p.tag.gender == gender and role in p.tag and p.tag.case == "nomn":
            forms = _paradigm(p)
            if forms:
                return forms
    raise ValueError(f"Incomplete pseudonym bank entry: {word}")


@lru_cache(maxsize=1)
def _bank_index():
    bits = {}
    words = {}
    for gender, roles in BANK.items():
        for role, pool in roles.items():
            for word in pool:
                bit = 1 << len(bits)
                bits[word] = bit
                for form in bank_forms(gender, role, word):
                    words[form.casefold()] = words.get(form.casefold(), 0) | bit
    return bits, words


def bank_words(text):
    _, words = _bank_index()
    result = 0
    for match in re.finditer(r"[А-Яа-яЁё]+", text):
        result |= words.get(match[0].casefold(), 0)
    return result


@dataclass(frozen=True, slots=True)
class Mention:
    gender: str
    roles: tuple
    forms: tuple
    cases: tuple
    surname_forms: tuple


def _word_options(word):
    pieces = word.split("-")
    options = {case: set() for case in CASES}
    for parts in itertools.product(*(_analyses(part) for part in pieces)):
        roles = [next(role for role in (S, N, P) if role in p.tag) for p in parts]
        genders = {p.tag.gender for p in parts if "ms-f" not in p.tag}
        if len(set(roles)) != 1 or len({p.tag.case for p in parts}) != 1 or len(genders) > 1:
            continue
        forms = [_paradigm(p) for p in parts]
        if all(forms):
            options[parts[0].tag.case].add((roles[0], next(iter(genders), None),
                                            tuple("-".join(row) for row in zip(*forms))))
    return options


_LEFT_GOVERNOR = re.compile(r"\b([А-Яа-яЁё]+)(?:[ \t]*([–—-])[ \t]*|[ \t]+)\Z")
_GOVERNED_CASE = {"к": "datv", "ко": "datv", "у": "gent", "для": "gent", "без": "gent", "от": "gent"}


def local_governor(text, start):
    head = _LEFT_GOVERNOR.search(text, max(0, start - 64), start)
    if head:
        word = head[1].lower()
        if head[2] or word in _GOVERNED_CASE:
            return word, bool(head[2])
    return None


def _governed_cases(governor):
    word, dashed = governor
    if not dashed:
        return {_GOVERNED_CASE[word]}
    # An appositive can share case with an animate noun of either gender.
    # Require all dictionary readings to support that construction.
    readings = _morph().parse(word)
    if all(len(p.methods_stack) == 1 and isinstance(p.methods_stack[0][0], DictionaryAnalyzer)
           and p.tag.POS == "NOUN" and p.tag.animacy == "anim" and p.tag.number == "sing"
           and p.tag.case in CASES and not p.tag.grammemes.intersection((S, N, P, "Geox", "Orgn"))
           for p in readings):
        return {p.tag.case for p in readings}
    return None


def analyze(text, allowed_cases=None):
    if len(text) > 128 or not re.fullmatch(WORD + "(?: " + WORD + "){0,2}", text):
        return None
    candidates = {}
    options = [_word_options(word) for word in text.split()]
    for case in CASES:
        if allowed_cases and case not in allowed_cases:
            continue
        for parts in itertools.product(*(word[case] for word in options)):
            roles = tuple(p[0] for p in parts)
            genders = {p[1] for p in parts if p[1] is not None}
            if roles not in ORDERS or len(genders) > 1:
                continue
            for gender in genders or ("masc", "femn"):
                key = gender, roles, tuple(p[2] for p in parts)
                candidates.setdefault(key, set()).add(case)
                if len(candidates) > 1:
                    return None
    if len(candidates) != 1:
        return None
    (gender, roles, forms), cases = next(iter(candidates.items()))
    family = set()
    for role, row in zip(roles, forms):
        if role == S:
            family.update(row)
            for parse in _analyses(row[0]):
                if S in parse.tag and parse.tag.gender == gender and parse.tag.case == "nomn":
                    family.update(p.word.title() for p in parse.lexeme if p.tag.number == "sing")
    return Mention(gender, roles, forms, tuple(i for i, c in enumerate(CASES) if c in cases), tuple(family))


class UnparsedLabel(str):
    """Negative dictionary result. A later unambiguous in-chat match still takes precedence."""
    __slots__ = ()
    mention = None


def _styled(value, sample):
    if value.startswith("<"):
        return value.replace("<PN_", "<PU_", 1) if sample.isupper() else value
    if sample.isupper():
        return value.upper()
    if sample.islower():
        return value.lower()
    return value



# This table only contains keyed component IDs and public bank slots. It holds
# no original names, word forms, messages or transcripts.
_database = threading.local()


def _connection(path):
    if getattr(_database, "path", None) != path:
        if hasattr(_database, "db"):
            _database.db.close()
        db = sqlite3.connect(path)
        db.execute("""CREATE TABLE IF NOT EXISTS assignments (
            scope BLOB NOT NULL, component BLOB NOT NULL, slot TEXT NOT NULL,
            PRIMARY KEY(scope, component), UNIQUE(scope, slot)) WITHOUT ROWID""")
        _database.db, _database.path = db, path
    return _database.db


def _family(role, gender, word):
    if role == S and gender == "femn" and word.endswith(("ова", "ева", "ёва", "ина", "ына", "ская", "цкая")):
        return word[:-2] + "ий" if word.endswith(("ская", "цкая")) else word[:-1]
    if role == P and word.endswith(("овна", "евна", "ёвна")):
        return word[:-2] + "ич"
    if role == P and word.endswith("ична"):
        return "Ильич" if word == "Ильинична" else word[:-2]
    return word


@lru_cache(maxsize=1)
def _slots():
    # If two bank entries can produce the same surface they share one lease,
    # including masculine and feminine members of a surname family.
    parents = {}
    seen = {}
    def root(word):
        while parents[word] != word:
            parents[word] = parents[parents[word]]
            word = parents[word]
        return word
    for gender, roles in BANK.items():
        for role, pool in roles.items():
            for word in pool:
                parents.setdefault(word, word)
                for form in (*bank_forms(gender, role, word), _family(role, gender, word)):
                    other = seen.setdefault(form, word)
                    a, b = root(word), root(other)
                    parents[max(a, b)] = min(a, b)
    return {word: root(word) for word in parents}


class Alias(str):
    def __new__(cls, value, mention, choices, seed):
        self = super().__new__(cls, value)
        self.mention, self.choices, self.seed = mention, choices, seed
        self.retained_bytes = (sys.getsizeof(self.__dict__) + sys.getsizeof(mention)
                               + sys.getsizeof(mention.surname_forms) + sum(map(sys.getsizeof, mention.surname_forms))
                               + sum(map(sys.getsizeof, (mention.roles, mention.forms, mention.cases, choices, seed)))
                               + sum(sys.getsizeof(row) + sum(map(sys.getsizeof, row)) for row in mention.forms))
        return self

    def __getnewargs__(self):
        return str(self), self.mention, self.choices, self.seed


OPAQUE = r"<P[NU]_[A-F0-9]{32}_[0-5]>"
# Treat identifiers as one unit. Only two independently issued components form a signature.
REPLY_WORDS = re.compile(OPAQUE + r"|[\w\\-]+")
PAIR = re.compile("(" + WORD + r")(?:\\?_)" + "(" + WORD + ")")


class NameBook:
    def __init__(self, seed, registry_path=None):
        self.seed = seed
        self.registry_scope = hmac.digest(seed, b"pii-component-registry/v1", "sha256")[:16]
        self.registry_path = registry_path
        self.reverse = {}
        self.sources = {}
        self.observed = {}
        self.unparsed = set()
        self.reserved = 0
        self.leases = {}
        self.occupied = {}
        self.components = {}
        self.surname_forms = set()
        self.literal_labels = set()
        self.literal_ids = set()

    def reserve_markers(self, text):
        if "<" in text:
            self.literal_labels.update(m[0] for m in _numbered.finditer(text))
        if "<P" in text:
            self.literal_ids.update(m[0][4:-3] for m in re.finditer(OPAQUE, text))

    def _opaque_id(self, identity):
        raw = repr(identity).encode()
        digest = hashlib.blake2b(raw, key=self.seed, digest_size=16).hexdigest().upper()
        while digest in self.literal_ids:
            digest = hashlib.blake2b(digest.encode(), key=self.seed, digest_size=16).hexdigest().upper()
        return digest

    def _choose(self, key, gender, role, real, is_occupied):
        pool = BANK[gender][role]
        start = int.from_bytes(key[:4], "big") % len(pool) if pool else 0
        reserved_slot = None
        for offset in range(len(pool)):
            word = pool[(start + offset) % len(pool)]
            slot = _slots().get(word, word)
            if slot in self.occupied:
                continue
            forms = bank_forms(gender, role, word)
            if _compatible_forms(forms, real) and not is_occupied(slot):
                if self.reserved & _bank_index()[0][word]:
                    reserved_slot = reserved_slot or slot
                    continue
                return slot
        return reserved_slot

    def _lease(self, key, gender, role, real):
        if key in self.leases:
            return self.leases[key]
        if self.registry_path:
            db = _connection(self.registry_path)
            query = "SELECT slot FROM assignments WHERE scope=? AND component=?"
            row = db.execute(query, (self.registry_scope, key)).fetchone()
            if row is None:
                with db:
                    db.execute("BEGIN IMMEDIATE")
                    row = db.execute(query, (self.registry_scope, key)).fetchone()
                    if row is None:
                        def occupied(slot):
                            found = db.execute("SELECT 1 FROM assignments WHERE scope=? AND slot=?",
                                               (self.registry_scope, slot)).fetchone()
                            if found:
                                self.occupied[slot] = True
                            return bool(found)
                        slot = self._choose(key, gender, role, real, occupied)
                        if slot is not None:
                            db.execute("INSERT INTO assignments VALUES(?,?,?)", (self.registry_scope, key, slot))
                            row = (slot,)
            slot = row[0] if row else None
        else:
            slot = self._choose(key, gender, role, real, self.occupied.__contains__)
        self.leases[key] = slot
        if slot is not None:
            self.occupied[slot] = key
        return slot

    def _single_forms(self, gender, role, real, hint):
        family = _family(role, gender, real[0])
        identity = (role, gender if role == N else "", family)
        key = hashlib.blake2b(repr(identity).encode(), key=self.seed, digest_size=16).digest()
        if hint and (self.registry_path or self.occupied.get(hint, key) == key):
            slot = self.leases.setdefault(key, hint)
            self.occupied[slot] = key
        else:
            slot = self._lease(key, gender, role, real)
        forms = None
        if slot:
            for word in _pool_by_slot(gender, role).get(slot, ()):
                row = bank_forms(gender, role, word)
                if (not self.reserved & _bank_index()[0][word] and _compatible_forms(row, real)
                        and all(self.reverse.get(a, b) == b for a, b in zip(row, real))):
                    forms = row
                    break
        return forms, slot

    def _component(self, gender, role, real, hint):
        cache_key = gender, role, real
        if cache_key in self.components:
            return self.components[cache_key]
        if "-" in real[0]:
            pieces = zip(*(word.split("-") for word in real))
            halves = [self._component(gender, role, piece, hint[i] if hint else None)
                      for i, piece in enumerate(pieces)]
            slot = tuple(part[1] for part in halves)
            forms = None
            if all(not part[0][0].startswith("<") for part in halves):
                forms = tuple("-".join(pair) for pair in zip(*(part[0] for part in halves)))
        else:
            forms, slot = self._single_forms(gender, role, real, hint)
        if forms is None:
            # Hash the complete paradigm too: a family can have two genders.
            digest = self._opaque_id(cache_key)
            forms = tuple(f"<PN_{digest}_{real.index(value)}>" for value in real)
        for alias, original in zip(forms, real):
            self.reverse[alias] = original
            previous = self.sources.get(original, alias)
            if previous != alias:
                # The input spelling alone cannot select a case (e.g. Любови).
                alias = f"<PN_{self._opaque_id(original)}_0>"
                self.reverse[alias] = original
            self.sources[original] = alias
        self.components[cache_key] = forms, slot
        return forms, slot

    def mask(self, text, hint=None, governor=None):
        if len(text) > 128 or not (text.istitle() or text.isupper()):
            return None
        surface = text.title()
        known = self.sources.get(surface)
        if known:
            return _styled(known, text)
        observation = (text, governor) if governor else text
        if observation in self.observed:
            return self.observed[observation]
        mention = hint if isinstance(hint, Mention) else hint.mention if hint is not None else analyze(text)
        if mention is None and governor and hint is None:
            cases = _governed_cases(governor)
            if cases:
                mention = analyze(text, cases)
        result = None
        if mention is None:
            self.unparsed.add(text)
        else:
            self.surname_forms.update(mention.surname_forms)
            choices = []
            words = []
            for i, (role, real, sample) in enumerate(zip(mention.roles, mention.forms, text.split())):
                prior = hint.choices[i] if isinstance(hint, Alias) and hint.seed == self.seed else None
                forms, slot = self._component(mention.gender, role, real, prior)
                choices.append(slot)
                variants = {forms[c] for c in mention.cases if real[c] == sample.title()}
                if len(variants) == 1:
                    words.append(_styled(variants.pop(), sample))
                elif variants:
                    words.append(_styled(self.sources[sample.title()], sample))
            if len(words) == len(mention.roles):
                result = Alias(" ".join(words), mention, tuple(choices), self.seed)
        self.observed[observation] = result
        return result

    def _original(self, word):
        if word.isupper() or word.istitle():
            original = self.reverse.get(word.replace("<PU_", "<PN_", 1)) or self.reverse.get(word.title())
            if original:
                return original if word.startswith("<PN_") else _styled(original, word)

    def matches(self, text):
        for match in REPLY_WORDS.finditer(text):
            word = match[0]
            if len(word) > 258:
                continue
            original = self._original(word)
            if original:
                yield match.start(), match.end(), original
            elif "_" in word and (pair := PAIR.fullmatch(word)):
                left, right = self._original(pair[1]), self._original(pair[2])
                if left and right:
                    yield match.start(), match.start() + pair.end(1), left
                    yield match.start() + pair.start(2), match.end(), right

    def restore(self, text):
        parts = []
        end = 0
        for start, stop, original in self.matches(text):
            parts.extend((text[end:start], original))
            end = stop
        return "".join(parts) + text[end:] if parts else text


@lru_cache(maxsize=8)
def _pool_by_slot(gender, role):
    result = {}
    for word in BANK[gender][role]:
        result.setdefault(_slots().get(word, word), []).append(word)
    return result


def _compatible_forms(fake, real):
    # Each output spelling must restore exactly one input spelling.
    return not set(fake).intersection(real) and len(set(fake)) == len(set(zip(fake, real)))


@lru_cache(maxsize=1)
def _common_forms():
    words = ("роман вера надежда любовь мороз лев роза лилия марка шар свет орёл "
             "сокол поле май мир цветок граф волк жук кот")
    forms = set()
    for word in words.split():
        for parsed in _morph().parse(word):
            if "NOUN" in parsed.tag and not parsed.tag.grammemes.intersection((S, N, P, "Geox")):
                forms.update(p.word.title() for p in parsed.lexeme if "Arch" not in p.tag)
    return forms


_ADDRESS = re.compile(r"(?:\bулиц[а-я]*|\bул\.|\bпроспект[а-я]*|\bпереул[а-я]*)\s+$", re.I)
_TITLE = re.compile(r"(?<![\w@\\-])(?:" + PAIR.pattern
                    + r"|[А-ЯЁ][А-Яа-яЁё]*(?:-[А-ЯЁ][А-Яа-яЁё]*)?)(?![\w@-]|\\_)")


def known_spans(text, book, start=0, stop=None):
    """Scan only a gap outside detector spans. Keep no index of unmatched words."""
    if not book.sources:
        return
    stop = len(text) if stop is None else stop
    words = iter(_TITLE.finditer(text, start, stop))
    left = next(words, None)
    while left is not None:
        right = next(words, None)
        word = left[0]
        if left[1] is not None:
            if all((part.istitle() or part.isupper()) and part.title() in book.sources for part in left.groups()):
                for index in (1, 2):
                    yield "NAME", *left.span(index)
            left = right
            continue
        if (len(word) <= 128 and (word.istitle() or word.isupper())
                and word.title() not in _common_forms()
                and not _ADDRESS.search(text[max(start, left.start() - 32):left.start()])):
            if (right and right.start() == left.end() + 1 and text[left.end()] == " "
                    and (word.title() in book.surname_forms or right[0].title() in book.surname_forms)
                    and (right[0].istitle() or right[0].isupper()) and right[0].title() not in _common_forms()):
                pair = text[left.start():right.end()]
                mention = getattr(book.observed.get(pair), 'mention', None) or analyze(pair)
                if (mention and set(mention.roles) == {S, N}
                        and pair.split()[mention.roles.index(S)].title() in book.surname_forms):
                    book.mask(pair, mention)
                    yield "NAME", left.start(), right.end()
                    left = next(words, None)
                    continue
            if word.title() in book.sources:
                yield "NAME", left.start(), left.end()
        left = right
