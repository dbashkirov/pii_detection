import pytest

from docker import dialog_names as names


def test_only_confirmed_names_create_secondary_spans():
    book = names.NameBook(b"empty")
    assert list(names.known_spans("Книга, Киров, Петрову. " * 2048, book)) == []
    book.mask("Иван Петров")
    text = "Книга, Киров, Петрову."
    assert [text[i:j] for _, i, j in names.known_spans(text, book)] == ["Петрову"]


@pytest.mark.parametrize("separator", ["_", r"\_"])
def test_markdown_pair_and_identifiers(separator):
    book = names.NameBook(b"pair")
    first, last = book.mask("Иван Петров").split()
    pair = first + separator + last
    assert book.restore("`" + pair + "`") == "`Иван" + separator + "Петров`"
    identifier = "report_" + pair + "_v2"
    assert book.restore(identifier) == identifier


@pytest.mark.parametrize("separator", ["_", r"\_"])
def test_known_signature_pasted_into_a_new_input(separator):
    book = names.NameBook(b"paste")
    first, last = book.mask("Иван Петров").split()
    raw = "Подпись: Иван" + separator + "Петров."
    assert mask_known(raw, book) == "Подпись: " + first + separator + last + "."
    identifier = "report_Иван" + separator + "Петров_v2"
    assert mask_known(identifier, book) == identifier


def mask_known(text, book):
    end = 0
    parts = []
    for _, start, stop in names.known_spans(text, book):
        parts.extend((text[end:start], book.mask(text[start:stop])))
        end = stop
    return "".join(parts) + text[end:]


@pytest.mark.parametrize(("phrase", "changed"), [
    ("С нами Инга Петрова.", True), ("Позвонили Марине Петровой.", True),
    ("ИНГА ПЕТРОВА.", True), ("Новый сотрудник Инга Соколова.", False),
    ("Адрес на улице Петрова.", False), ("Успех Инги отметили.", False),
])
def test_family_anchor_requires_agreement_and_a_confirmed_surname(phrase, changed):
    book = names.NameBook(b"family-anchor")
    book.mask("Иван Петров")
    result = mask_known(phrase, book)
    assert (result != phrase) == changed
    if changed:
        assert all(w.lower() not in result.lower() for w in ("Инга", "Марине", "Петров"))
    assert book.restore(result) == phrase


@pytest.fixture
def bank_patch(monkeypatch):
    from functools import lru_cache
    for attr in ("_bank_index", "_slots", "_pool_by_slot"):
        original = getattr(names, attr)
        monkeypatch.setattr(names, attr, lru_cache(maxsize=8)(original.__wrapped__))
    return monkeypatch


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


def test_compound_name_preserves_hyphen_and_both_declensions():
    book = names.NameBook(b"compound")
    nominative = book.mask("Анна-Мария")
    assert nominative.count("-") == 1
    assert book.mask("Анна") == nominative.split("-")[0]
    dative = book.mask("Анне-Марии")
    assert dative.count("-") == 1 and dative != nominative
    assert book.restore("(" + dative + ")") == "(Анне-Марии)"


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
    assert first.split()[0] == second.split()[0]
    assert book.restore(book.mask("Анну")) == "Анну"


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


def test_exhausted_bank_falls_back_without_stealing_an_existing_binding(bank_patch):
    for role, pool in names.BANK["masc"].items():
        bank_patch.setitem(names.BANK["masc"], role, pool[:1])
    book = names.NameBook(b"same")
    first = book.mask("Петров Иван Сергеевич")
    assert first
    overflow = book.mask("Сидоров Борис Викторович")
    assert "<" in overflow
    assert book.restore(overflow) == "Сидоров Борис Викторович"
    mixed = book.mask("Петров Борис Сергеевич").split()
    assert mixed == [first.split()[0], overflow.split()[1], first.split()[2]]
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


def test_ambiguous_fake_case_is_rejected_even_with_a_known_gender(bank_patch):
    from functools import lru_cache
    pool = ["Мария", "Ирина"]
    bank_patch.setitem(names.BANK["femn"], names.N, pool)
    bank_patch.setattr(names, "_bank_index", lru_cache(maxsize=1)(names._bank_index.__wrapped__))
    book = names.NameBook(b"case-collision")
    assert book.mask("Анна") == "Ирина"
    assert book.restore("Нет Ирины. К Ирине.") == "Нет Анны. К Анне."
    pool.pop()
    other = names.NameBook(b"case-collision")
    opaque = other.mask("Анна")
    assert opaque.startswith("<") and other.restore(opaque) == "Анна"


def test_registry_survives_eviction_restart_and_reordered_history(tmp_path, bank_patch):
    path = str(tmp_path / "chat.sqlite")
    bank_patch.setitem(names.BANK["femn"], names.N, ["Ирина"])
    def request(seed=b"one"):
        return names.NameBook(seed, registry_path=path)
    old = request()
    assert old.mask("Анна") == "Ирина"
    over = request()
    marker = over.mask("Ольга")
    assert marker.startswith("<") and over.restore(marker) == "Ольга"
    again = request()
    assert again.mask("Ольга") == marker
    assert again.mask("Анна") == "Ирина"
    assert again.mask("Ольгу") != marker
    assert old.restore("Ирина") == "Анна"
    assert request(b"other").mask("Ольга") == "Ирина"


def test_two_workers_competing_for_the_last_slot(tmp_path, bank_patch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    bank_patch.setitem(names.BANK["femn"], names.N, ["Ирина"])
    path = str(tmp_path / "workers.sqlite")
    barrier = Barrier(2)
    def assign(real):
        book = names.NameBook(b"workers", registry_path=path)
        barrier.wait()
        alias = book.mask(real)
        assert book.restore(alias) == real
        return alias
    with ThreadPoolExecutor(2) as workers:
        results = list(workers.map(assign, ["Анна", "Ольга"]))
    assert results.count("Ирина") == 1
    for real, alias in zip(["Анна", "Ольга"], results):
        assert names.NameBook(b"workers", registry_path=path).mask(real) == alias


@pytest.mark.parametrize(("full", "sample", "keep"), [
    ("Марк Белов", "Марка стали указана в паспорте.", True),
    ("Марк Белов", "Обсудили это с Марком.", False),
    ("Лев Белов", "Льва заметили у водопоя.", True),
    ("Роза Белова", "Розы зацвели у окна.", True),
    ("Лилия Белова", "Лилии цветут в июле.", True),
    ("Любовь Белова", "Любовью к музыке он обязан семье.", True),
    ("Любовь Белова", "Ответ передали Любови.", False),
    ("Иван Пушкин", "Офис на улице Пушкина.", True),
    ("Иван Путин", "Пригласили Путина.", False),
])
def test_secondary_matches_have_word_form_specific_exceptions(full, sample, keep):
    book = names.NameBook(b"lexicon")
    assert book.mask(full)
    masked = mask_known(sample, book)
    assert (masked == sample) == keep
    assert book.restore(masked) == sample


def test_uppercase_overflow_echo_preserves_the_original_case(bank_patch):
    bank_patch.setitem(names.BANK["femn"], names.N, [])
    book = names.NameBook(b"case")
    alias = book.mask("АННА")
    assert book.restore(alias) == "АННА"
    assert book.restore(book.mask("Анна")) == "Анна"


def test_paired_families_share_the_same_surname_in_both_genders():
    book = names.NameBook(b"family")
    masc = book.mask("Иван Белов").split()[1]
    femn = book.mask("Анна Белова").split()[1]
    assert femn == masc + "а"
    assert book.restore(book.mask("Белову")) == "Белову"


def test_ambiguous_given_case_keeps_the_other_component_and_round_trips():
    book = names.NameBook(b"ambiguous-case")
    full = book.mask("Любови Беловой")
    assert full and len(full.split()) == 2
    assert book.restore(full) == "Любови Беловой"


def test_overflow_after_many_evictions_does_not_append_rows(tmp_path, bank_patch):
    import sqlite3
    path = str(tmp_path / "capacity.sqlite")
    bank_patch.setitem(names.BANK["femn"], names.N, ["Ирина"])
    original = names.NameBook(b"full", path).mask("Анна")
    tokens = set()
    for word in ("Ольга", "Татьяна", "Инна", "Светлана", "Тамара", "Елена", "Нина"):
        fresh = names.NameBook(b"full", path)
        token = fresh.mask(word)
        assert token.startswith("<") and fresh.restore(token) == word
        assert token not in tokens
        tokens.add(token)
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT COUNT(*) FROM assignments").fetchone() == (1,)
    assert names.NameBook(b"full", path).mask("Анна") == original


def test_fresh_process_reads_a_previously_contested_bank_slot(tmp_path, bank_patch):
    import subprocess
    import sys
    path = str(tmp_path / "restart.sqlite")
    bank_patch.setitem(names.BANK["femn"], names.N, ["Ирина"])
    book = names.NameBook(b"restart", path)
    assert book.mask("Ольга") == "Ирина"
    marker = book.mask("Анна")
    code = (
        "import sys; from docker import dialog_names as n; "
        "n.BANK['femn'][n.N] = ['Ирина']; b=n.NameBook(b'restart',sys.argv[1]); "
        "assert b.mask('Анна') == sys.argv[2]; assert b.mask('Ольга') == 'Ирина'"
    )
    subprocess.run([sys.executable, "-c", code, path, marker], check=True)


def test_literal_overflow_marker_after_eviction_cannot_be_restored_as_someone_else(bank_patch):
    bank_patch.setitem(names.BANK["femn"], names.N, [])
    literal = names.NameBook(b"literal-code").mask("Анна")
    fresh = names.NameBook(b"literal-code")
    fresh.reserve_markers(literal)
    actual = fresh.mask("Анна")
    assert actual != literal
    assert fresh.restore(f"{literal} | {actual}") == f"{literal} | Анна"


def test_secondary_lookup_cost_depends_on_positions_in_text_not_the_number_of_people():
    class Counted(dict):
        lookups = 0

        def get(self, key, default=None):
            self.lookups += 1
            return super().get(key, default)

        def __iter__(self):
            raise AssertionError("full component index traversal")

    book = names.NameBook(b"cost")
    book.mask("Иван Белов")
    book.sources = Counted(book.sources)
    book.sources.update((str(i), str(i)) for i in range(10_000))
    for words in (100, 1000, 10000):
        text = "Помогли Ивану. " * words
        book.sources.lookups = 0
        masked = mask_known(text, book)
        assert "Ивану" not in masked
        assert 0 < book.sources.lookups <= 4 * words
