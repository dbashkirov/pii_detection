import pytest

from docker import dialog_names as names


@pytest.mark.parametrize(("text", "gender"), [
    ("Ивану Петрову", "masc"), ("Анну Петрову", "femn"), ("Никита", "masc"),
    ("Илья", "masc"), ("Саша Викторовна", "femn"), ("Олег Шевченко", "masc"),
    ("Саша", None), ("Женя", None), ("Петрову", None),
    ("Анна Сергеевич", None), ("Ким", None), ("Qwerty", None),
])
def test_agreement(text, gender):
    parsed = names.analyze(text)
    assert (parsed.gender if parsed else None) == gender


def test_issue_letter_and_reverse_in_new_case_and_order():
    book = names.NameBook(b"test")
    sender = book.mask("Сидоровой Анны Викторовны")
    recipient = book.mask("Петрову Ивану Сергеевичу")
    assert sender and recipient
    assert names.analyze(sender).gender == "femn"
    assert names.analyze(recipient).gender == "masc"
    head = book.mask("Сидорова Анна Викторовна").split()
    other = book.mask("Петров Иван Сергеевич").split()
    assert book.restore("Уважаемый " + " ".join(other[1:]) + "!") == "Уважаемый Иван Сергеевич!"
    assert book.restore("С уважением, " + " ".join(head[1:] + head[:1]) + ".") == "С уважением, Анна Викторовна Сидорова."
    assert book.restore(sender + " / " + recipient) == "Сидоровой Анны Викторовны / Петрову Ивану Сергеевичу"


def test_reversible_six_cases_and_indeclinable_surname():
    book = names.NameBook(b"cases")
    for value in ("Анна", "Анны", "Анне", "Анну", "Анной", "Олег Шевченко", "Олегу Шевченко",
                  "Анна-Мария", "Анне-Марии"):
        masked = book.mask(value)
        assert masked and masked != value
        assert book.restore("(" + masked + ")") == "(" + value + ")"


def test_bank_has_regular_dictionary_forms_for_each_role_and_case():
    for gender, roles in names.BANK.items():
        for role, words in roles.items():
            for word in words:
                forms = names.bank_forms(gender, role, word)
                assert len(forms) == 6 and forms[0] == word
                assert len(set(forms)) >= (3 if gender == "femn" and role == names.S else 4)
                assert not any({"NOUN", "inan", "nomn"} <= p.tag.grammemes
                               and not p.tag.grammemes.intersection(("Name", "Surn", "Patr", "Geox", "Orgn", "Trad"))
                               for p in names._morph().parse(word)), word


@pytest.mark.parametrize("text", ["Анною", "анна", "АнНа", "Анна-мария", "Петров ИВАН Сергеевич"])
def test_alias_or_neutral_fallback_preserves_the_exact_spelling(text):
    book = names.NameBook(b"spelling")
    alias = book.mask(text)
    if alias is not None:
        assert book.restore(alias) == text


def test_two_people_with_the_same_given_name_keep_distinct_bindings():
    book = names.NameBook(b"branch")
    first = book.mask("Анна Белова")
    second = book.mask("Анна Соколова")
    assert first and second and first != second
    assert book.restore(second + ", " + first) == "Анна Соколова, Анна Белова"
    assert book.mask("Анну") is None


def test_literal_bank_name_elsewhere_in_the_prompt_is_not_revealed_as_someone_else():
    real = "Анна Викторовна Сидорова"
    candidate = names.NameBook(b"literal").mask(real)
    literal = "Открытый пример — " + candidate + "."
    book = names.NameBook(b"literal")
    book.reserved = names.bank_words(literal)
    replacement = book.mask(real)
    assert replacement and replacement != candidate
    assert book.restore(literal + " " + replacement) == literal + " " + real


@pytest.mark.parametrize("value", ["Никита", "Илья"])
def test_masculine_name_ending_in_a_vowel_gets_a_reversible_masculine_alias(value):
    book = names.NameBook(b"vowel")
    alias = book.mask(value)
    assert alias and names.analyze(alias).gender == "masc"
    assert book.restore(alias) == value


def test_exhausted_bank_falls_back_without_stealing_an_existing_binding(monkeypatch):
    for role, pool in names.BANK["masc"].items():
        monkeypatch.setitem(names.BANK["masc"], role, pool[:1])
    book = names.NameBook(b"same")
    first = book.mask("Петров Иван Сергеевич")
    assert first
    assert book.mask("Сидоров Борис Викторович") is None
    assert book.restore(first) == "Петров Иван Сергеевич"


def test_model_can_use_all_six_cases_after_a_single_mention():
    book = names.NameBook(b"six")
    alias = book.mask("Анна")
    forms = names.bank_forms("femn", names.N, alias)
    frames = ("Это ", "Нет ", "К ", "Вижу ", "С ", "Об ")
    reply = ". ".join(frame + word for frame, word in zip(frames, forms))
    assert book.restore(reply) == "Это Анна. Нет Анны. К Анне. Вижу Анну. С Анной. Об Анне"


def test_unrelated_word_and_hyphenated_continuation_are_left_intact():
    book = names.NameBook(b"edges")
    alias = book.mask("Анна")
    literal = f"{alias}град и {alias}-Экспресс"
    assert book.restore(f"{literal}; ({alias})") == f"{literal}; (Анна)"


def test_unrelated_literal_does_not_renumber_people_after_eviction():
    real = "Петров Иван Сергеевич"
    first = names.NameBook(b"evicted").mask(real)
    for other in names.BANK["masc"][names.N]:
        if other in first.split():
            continue
        fresh = names.NameBook(b"evicted")
        fresh.reserved = names.bank_words(other)
        assert fresh.mask(real) == first


def test_proxy_can_copy_the_request_snapshot():
    import copy
    book = names.NameBook(b"snapshot")
    alias = book.mask("Иван Сергеевич")
    assert copy.deepcopy(book).restore(alias) == "Иван Сергеевич"


def test_ambiguous_fake_case_is_rejected_even_with_a_known_gender(monkeypatch):
    from functools import lru_cache
    pool = ["Мария", "Ирина"]
    monkeypatch.setitem(names.BANK["femn"], names.N, pool)
    monkeypatch.setattr(names, "_bank_index", lru_cache(maxsize=1)(names._bank_index.__wrapped__))
    book = names.NameBook(b"case-collision")
    assert book.mask("Анна") == "Ирина"
    assert book.restore("Нет Ирины. К Ирине.") == "Нет Анны. К Анне."
    pool.pop()
    assert names.NameBook(b"case-collision").mask("Анна") is None
