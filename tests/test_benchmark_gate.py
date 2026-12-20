from benchmark import correct_card_checksums, measure_document, regressions_by_class


def test_counts_distinct_worsened_examples_per_class():
    # Each pair is (false positives, false negatives) in one document.
    baseline = {"NAME": {"known": (0, 1), "fixed": (1, 0)}}
    current = {
        "NAME": {"known": (0, 1), "a": (0, 4), "b": (1, 0)},
        "EMAIL": {"x": (0, 1)},
    }
    changes, failures = regressions_by_class(baseline, current)
    assert changes == {"NAME": ["a", "b"], "EMAIL": ["x"]}
    assert failures == []

    current["NAME"]["known"] = (0, 2)
    changes, failures = regressions_by_class(baseline, current)
    assert changes["NAME"] == ["a", "b", "known"]
    assert failures == ["NAME"]


def test_text_match_preserves_type_and_number_of_mentions():
    gold = [("NAME", "Иван"), ("NAME", "ИВАН"), ("ADDRESS", "Сухой  Лог")]
    predictions = [("NAME", "иван"), ("NAME", "Иван"), ("NAME", "Иван"), ("NAME", "Сухой Лог")]
    assert measure_document(gold, predictions) == {"NAME": (2, 2, 0), "ADDRESS": (0, 0, 1)}
    assert measure_document([("ADDRESS", "Сухой  Лог")], [("ADDRESS", "сухой лог")]) == {
        "ADDRESS": (1, 0, 0)
    }


def test_benchmark_repairs_only_annotated_card_and_preserves_offsets():
    text = "4111 1111 1111 1118 / 4111 1111 1111 1118"
    entities = [{"type": "BANK_CARD_NUMBER", "start": 22, "end": 41}]
    assert correct_card_checksums(text, entities) == "4111 1111 1111 1118 / 4111 1111 1111 1111"
