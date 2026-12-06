"""Russian personal names with dictionary agreement and reversible case forms."""
import hashlib
import heapq
import hmac
import itertools
import os
import re
import secrets
import sys
from dataclasses import dataclass
from functools import lru_cache

import pymorphy3
from pymorphy3.units import DictionaryAnalyzer


CASES = ("nomn", "gent", "datv", "accs", "ablt", "loct")
S, N, P = "Surn", "Name", "Patr"
ORDERS = ((S, N, P), (N, P, S), (N, S), (S, N), (N, P), (N,), (S,))
WORD = r"[А-Яа-яЁё]+(?:-[А-Яа-яЁё]+)?"
WORDS = re.compile(r"(?<![\w-])" + WORD + r"(?![\w-])")
SUR = "Тарасов Беляев Ларионов Никитин Осипов Прохоров Рябов Савин Устинов Харитонов Сафонов Родионов".split()
BANK = {
    "masc": {S: SUR, N: "Денис Кирилл Олег Тимур Глеб Филипп Матвей Ярослав Павел Виктор Никита Илья Кузьма".split(),
             P: "Андреевич Олегович Павлович Романович Кириллович Денисович Глебович Тимурович".split()},
    "femn": {S: [w + "а" for w in SUR], N: "Ирина Полина Алина Лариса Нина Дарья Ульяна Кристина Елена Милана".split(),
             P: "Андреевна Олеговна Павловна Романовна Кирилловна Денисовна Глебовна Тимуровна".split()},
}
if os.getenv("LITELLM_MASTER_KEY"):
    _secret = hmac.digest(os.environ["LITELLM_MASTER_KEY"].encode(), b"pii-dialog/name-bank/v1", "sha256")
else:
    _secret = secrets.token_bytes(32)
_numbered = re.compile(r"<([A-Z][A-Z_0-9]*)_[0-9]+>")


def scope_seed(namespace):
    return hashlib.blake2b(namespace, key=_secret, digest_size=16).digest()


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
    pattern = re.compile(r"(?<!\w)(?:" + "|".join(sorted(words, key=len, reverse=True)) + r")(?!\w)", re.I)
    return bits, words, pattern


def bank_words(text):
    _, words, pattern = _bank_index()
    result = 0
    for match in pattern.finditer(text):
        result |= words[match[0].casefold()]
    return result


@dataclass(frozen=True, slots=True)
class Mention:
    gender: str
    roles: tuple
    forms: tuple
    cases: tuple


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


def analyze(text):
    if len(text) > 128 or not re.fullmatch(WORD + "(?: " + WORD + "){0,2}", text):
        return None
    candidates = {}
    options = [_word_options(word) for word in text.split()]
    for case in CASES:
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
    return Mention(gender, roles, forms, tuple(i for i, c in enumerate(CASES) if c in cases))


@dataclass(frozen=True, slots=True)
class Choice:
    fake: dict
    reverse: dict
    strong: set
    bits: int

    def weight(self):
        return (sys.getsizeof(self) + sys.getsizeof(self.fake) + sys.getsizeof(self.reverse)
                + sys.getsizeof(self.strong) + sum(sys.getsizeof(row) for row in self.fake.values())
                + sum(sys.getsizeof(w) for row in self.fake.values() for w in row)
                + sum(sys.getsizeof(a) + sys.getsizeof(b) for a, b in self.reverse.items()))


class Alias(str):
    """Keep the original analysis and the validated substitution with the cache entry."""

    def __new__(cls, value, mention, choice, seed):
        self = super().__new__(cls, value)
        self.mention = mention
        self.choice = choice
        self.seed = seed
        self.retained_bytes = (sys.getsizeof(self.__dict__) + sys.getsizeof(mention)
                               + sum(sys.getsizeof(x) for x in (mention.roles, mention.forms, mention.cases))
                               + sum(sys.getsizeof(row) + sum(map(sys.getsizeof, row)) for row in mention.forms)
                               + choice.weight() + sys.getsizeof(seed))
        return self

    def __getnewargs__(self):
        return str(self), self.mention, self.choice, self.seed


class UnparsedLabel(str):
    """Negative dictionary result. A later unambiguous in-chat match still takes precedence."""
    __slots__ = ()
    mention = None


def _styled(value, sample):
    if sample.isupper():
        return value.upper()
    if sample.islower():
        return value.lower()
    return value


class NameBook:
    def __init__(self, seed):
        self.seed = seed
        self.people = {}
        self.reverse = {}
        self.sources = {}
        self.observed = {}
        self.unparsed = set()
        self.reserved = 0
        self.issued = {}

    def _compatible(self, choice):
        return (not choice.bits & self.reserved
                and all(self.reverse.get(a, choice.reverse[a]) == choice.reverse[a] for a in choice.strong)
                and all(self.issued.get(a, r) == r for a, r in choice.reverse.items()))

    def _choose(self, mention, original):
        key = mention.gender, tuple(sorted((r, f[0]) for r, f in original.items()))
        identity = repr(key).encode()
        source_words = {part for row in original.values() for word in row for part in word.split("-")}
        bank_bits = _bank_index()[0]
        # A finite bank and bounded attempts give a predictable neutral fallback.
        for attempt in range(32):
            digest = hashlib.blake2b(identity + bytes([attempt]), key=self.seed, digest_size=16).digest()
            fake = {}
            bits = 0
            for i, role in enumerate((S, N, P)):
                if role not in original:
                    continue
                pool = BANK[mention.gender][role]
                word = pool[digest[i] % len(pool)]
                bits |= bank_bits[word]
                forms = bank_forms(mention.gender, role, word)
                if "-" in original[role][0]:
                    if len(pool) < 2:
                        return None
                    second = pool[(digest[i] + 1 + digest[i + 3] % (len(pool) - 1)) % len(pool)]
                    bits |= bank_bits[second]
                    forms = tuple(a + "-" + b for a, b in zip(forms, bank_forms(mention.gender, role, second)))
                fake[role] = forms
            if bits & self.reserved or any(part in source_words for row in fake.values()
                                           for word in row for part in word.split("-")):
                continue
            pairs = {}
            strong = set()
            valid = True
            for order in ORDERS:
                if not all(r in original for r in order):
                    continue
                for c in range(len(CASES)):
                    alias = " ".join(fake[r][c] for r in order)
                    real = " ".join(original[r][c] for r in order)
                    if pairs.setdefault(alias, real) != real:
                        valid = False
                    if len(order) >= min(2, len(original)):
                        strong.add(alias)
            choice = Choice(fake, pairs, strong, bits)
            if valid and self._compatible(choice):
                return choice
        return None

    def mask(self, text, hint=None):
        if len(text) > 128 or not (text.istitle() or text.isupper()):
            return None
        surface = text.title()
        if surface in self.sources:
            known = self.sources[surface]
            if known and self.reverse.get(known[1]) == surface:
                self.issued[known[1]] = surface
                return _styled(known[1], text)
            return None
        if text in self.observed:
            return self.observed[text]
        mention = hint.mention if hint is not None else analyze(text)
        result = None
        if mention is None:
            self.unparsed.add(text)
        if mention:
            original = dict(zip(mention.roles, mention.forms))
            key = mention.gender, tuple(sorted((r, f[0]) for r, f in original.items()))
            if key not in self.people:
                if hint is not None and hint.seed == self.seed and self._compatible(hint.choice):
                    choice = hint.choice
                else:
                    choice = self._choose(mention, original)
                self.people[key] = choice
                if choice:
                    for alias, real in choice.reverse.items():
                        self.reverse[alias] = real if self.reverse.get(alias, real) == real else None
                        prior = self.sources.get(real, (key, alias))
                        self.sources[real] = prior if prior == (key, alias) else None
            choice = self.people[key]
            if choice:
                fake = choice.fake
                variants = {" ".join(_styled(fake[role][c], word) for role, word in zip(mention.roles, text.split()))
                            for c in mention.cases}
                if len(variants) == 1:
                    candidate = variants.pop()
                    if self.reverse.get(candidate.title()) == surface:
                        self.issued[candidate.title()] = surface
                        if hint == candidate and hint.choice is choice:
                            result = hint
                        else:
                            result = Alias(candidate, mention, choice, self.seed)
        self.observed[text] = result
        return result

    def matches(self, text):
        # At most three dictionary lookups per word; never replace a substring.
        words = iter(WORDS.finditer(text))
        pending = []
        while True:
            while len(pending) < 3:
                word = next(words, None)
                if word is None:
                    break
                pending.append(word)
            if not pending:
                return
            for n in range(len(pending), 0, -1):
                group = pending[:n]
                if any(b.start() != a.end() + 1 or text[a.end()] != " " for a, b in zip(group, group[1:])):
                    continue
                word = text[group[0].start():group[-1].end()]
                normal = word.title()
                original = self.reverse.get(normal)
                if original and (word == normal or word.isupper()):
                    yield group[0].start(), group[-1].end(), _styled(original, word)
                    del pending[:n]
                    break
            else:
                pending.pop(0)

    def restore(self, text):
        parts = []
        end = 0
        for start, stop, original in self.matches(text):
            parts.extend((text[end:start], original))
            end = stop
        return "".join(parts) + text[end:] if parts else text
