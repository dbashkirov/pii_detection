import math
import re
from collections import Counter
from typing import List, Optional

from presidio_analyzer import EntityRecognizer, RecognizerResult
from presidio_analyzer.nlp_engine import NlpArtifacts

from .security_codes import numeric_values


# ── Энтропия ──────────────────────────────────────────────────────────────────

def _entropy(s: str) -> float:
    if len(s) < 2:
        return 0.0
    n = len(s)
    return -sum((c / n) * math.log2(c / n) for c in Counter(s).values())


# ── Type 1: специфические форматы ─────────────────────────────────────────────

_SPECIFIC: list[tuple[re.Pattern, float]] = [
    (re.compile(r'eyJ[A-Za-z0-9_-]+\.eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+'), 0.95),  # JWT
    (re.compile(r'\bgh[psoure]_[A-Za-z0-9]{36,}\b'), 0.95),  # GitHub
    (re.compile(r'\bgithub_pat_[A-Za-z0-9_]{20,}\b'), 0.95),  # GitHub PAT
    (re.compile(r'\bglpat-[A-Za-z0-9_-]{20,}\b'), 0.95),  # GitLab
    (re.compile(r'\bsk-[A-Za-z0-9\-]{20,}\b'), 0.95),  # OpenAI / Anthropic
    (re.compile(r'\b(sk|rk)_(live|test)_[A-Za-z0-9]{24,}\b'), 0.95),  # Stripe
    (re.compile(r'\bAKIA[0-9A-Z]{16}\b'), 0.95),  # AWS
    (re.compile(r'\bhf_[A-Za-z0-9]{20,}\b'), 0.95),  # HuggingFace
    (re.compile(r'\b\d{8,10}:[A-Za-z0-9_-]{35}\b'), 0.95),  # Telegram
]

# Candidate separators may be part of a token. Equals is padding only at the end.
_CAND_RE = re.compile(r"[A-Za-z0-9+/_-]+(?:\.[A-Za-z0-9+/_-]+)*={0,2}")
_SECRET_FIELD = r"(?:api[ _-]?(?:key|token|ключ)|ключ(?: api)?|токен|token|секрет|secret|password|passphrase|пароль)"
_FIELD = rf"(?:{_SECRET_FIELD}|api)"
_VALUE_LABEL = re.compile(rf"""\b(?:{_FIELD}["']?[ \t]*[:=]|bearer\b)[ \t]*["']?\Z""", re.I)
_QUOTED = re.compile(rf"""\b(?P<field>{_FIELD})["']?[ \t]*[:=][ \t]*(?:"((?:\\[^\r\n]|[^"\\\r\n])+)"|'((?:\\[^\r\n]|[^'\\\r\n])+)')""", re.I)
URI_PASSWORD = re.compile(r"""(?<=[a-z0-9+.%-])://[^\s/@:?#]+:([^\s/@?#]+)@(?=[\w\[])""", re.I)
_REFERENCE = re.compile(r"\$(?:\{[^}]+\}|[A-Za-z_]\w*)\Z")
# Entropy can support an opaque value in natural language even without a formal assignment.
_CREDENTIAL_WORD = re.compile(
    r"\b(?:токен\w*|ключ(?:а|ом|и)?|парол[ья]\w*|секрет\w*|подтверждени[ея]|"
    r"верификации|восстановления|token|key|secret|password|credentials|bearer)\b", re.I)
_IDENTIFIER = re.compile(r"[a-z]+(?:[./_-][a-z]+)+|[A-Z]+(?:_[A-Z]+)+")
_CAMEL_WORDS = re.compile(r"(?:[a-z]+\.)*[A-Za-z][a-z]+(?:[A-Z][a-z]{2,}){2,}(?:\.[A-Za-z]+)*")
_HASH_LENGTHS = {32, 40, 56, 64, 96, 128}
_HEX_RE = re.compile(r'[0-9a-fA-F]+')
_HASH_LABEL = (
    r'(?:(?P<algorithm>md5|sha(?:1|224|256|384|512))|digest|checksum|commit|hash|'
    r'коммит(?:а|у|ом|е)?|х[эе]ш(?:а|у|ем|е)?)'
    r'(?:[ \t]+(?:образа|файла|коммита))?'
)
_HASH_BEFORE = re.compile(rf'\b{_HASH_LABEL}[ \t]*:?[ \t]*\Z', re.IGNORECASE)
_HASH_AFTER = re.compile(rf'[ \t]*\([ \t]*{_HASH_LABEL}[ \t]*\)', re.IGNORECASE)
_SECRET_BEFORE_ALGORITHM = re.compile(
    rf'\b(?:{_SECRET_FIELD}|key|bearer)\b[^.!?;\n:=@]{{0,40}}[:=]?[ \t]*\Z', re.I)


def _is_technical_hash(text: str, start: int, end: int) -> bool:
    if end - start not in _HASH_LENGTHS or not _HEX_RE.fullmatch(text, start, end):
        return False
    label = _HASH_BEFORE.search(text, max(0, start - 40), start)
    if label and label["algorithm"]:
        # "token: sha256:…" supplies a secret. A nearby mention alone is weaker.
        return not _SECRET_BEFORE_ALGORITHM.search(text, max(0, start - 65), label.start())
    return bool(label or _HASH_AFTER.match(text, end))

_NO_CTX = (3.5, 32)  # (min_entropy, min_len) без контекста
_CTX = (3.3, 16)  # с контекстом

class TokenRecognizer(EntityRecognizer):
    def __init__(self):
        super().__init__(supported_entities=["TOKEN"], name="TokenRecognizer")

    def load(self):
        pass

    def analyze(
            self,
            text: str,
            entities: List[str],
            nlp_artifacts: Optional[NlpArtifacts] = None,
    ) -> List[RecognizerResult]:
        scores = {}

        def add(span, score):
            scores[span] = max(score, scores.get(span, 0))

        for pattern, score in _SPECIFIC:
            for match in pattern.finditer(text):
                add(match.span(), score)

        for match in URI_PASSWORD.finditer(text):
            if not _REFERENCE.fullmatch(match[1]):
                add(match.span(1), 0.90)
        for match in _QUOTED.finditer(text):
            value = match[match.lastindex]
            # Bare "api" is also commonly a version or endpoint setting.
            if match["field"].lower() == "api":
                if len(value) < _CTX[1] or _entropy(value) < _CTX[0]:
                    continue
            if not _REFERENCE.fullmatch(value):
                add(match.span(match.lastindex), 0.90)

        for match in _CAND_RE.finditer(text):
            start, end = match.span()
            candidate = match[0]
            if len(candidate) < _CTX[1]:
                continue
            before = text[max(0, start - 65):start]
            labelled = bool(_VALUE_LABEL.search(before))
            if not labelled and _IDENTIFIER.fullmatch(candidate):
                continue
            if before.endswith(("${", "$")) and _REFERENCE.fullmatch(
                text[start - 2:end + 1] if before.endswith("${") else text[start - 1:end]
            ):
                continue
            clause = re.split(r"[.!?;\n]", before)[-1]
            context = labelled or bool(_CREDENTIAL_WORD.search(clause))
            if not context and (_CAMEL_WORDS.fullmatch(candidate)
                                or ("." in candidate and all(part.isalpha() for part in candidate.split("."))
                                    and re.search(r"[a-z][A-Z][a-z]", candidate))):
                continue
            entropy, length = _CTX if context else _NO_CTX
            if len(candidate) < length or _entropy(candidate) < entropy:
                continue
            if not labelled and _is_technical_hash(text, start, end):
                continue
            add((start, end), 0.90 if labelled else 0.75 if context else 0.65)

        for span in numeric_values(text, "TOKEN"):
            add(span, 0.80)

        # A quoted value or URI password may itself contain a shorter generic candidate.
        results = []
        last_end = 0
        for start, end in sorted(scores, key=lambda span: (span[0], -span[1])):
            if start >= last_end:
                results.append(RecognizerResult("TOKEN", start, end, scores[start, end]))
                last_end = end
        return results
