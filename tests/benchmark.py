from collections import Counter


REGRESSION_LIMIT = 3


def measure_document(gold, predictions):
    """Notebook text-match: one match per occurrence, with normalized text and exact type."""
    def counts(entities):
        return Counter((label, " ".join(value.lower().split())) for label, value in entities)

    expected, actual = counts(gold), counts(predictions)
    totals = {}
    for column, counts_by_value in enumerate((expected & actual, actual - expected, expected - actual)):
        for (label, _), n in counts_by_value.items():
            totals.setdefault(label, [0, 0, 0])[column] += n
    return {label: tuple(values) for label, values in totals.items()}


def correct_card_checksums(text, entities):
    """Apply the benchmark notebook's Luhn correction before detection and scoring."""
    for entity in entities:
        if entity["type"] != "BANK_CARD_NUMBER":
            continue
        positions = [i for i in range(entity["start"], entity["end"]) if text[i].isdigit()]
        total = 0
        for index, position in enumerate(reversed(positions[:-1])):
            digit = int(text[position])
            if index % 2 == 0:
                digit *= 2
                if digit > 9:
                    digit -= 9
            total += digit
        check = positions[-1]
        text = text[:check] + str(-total % 10) + text[check + 1:]
    return text


def regressions_by_class(baseline, current):
    """Compare (FP, FN) counts for each class and document."""
    changes = {}
    for label, documents in current.items():
        previous = baseline.get(label, {})
        worsened = []
        for doc_id, (fp, fn) in documents.items():
            old_fp, old_fn = previous.get(doc_id, (0, 0))
            if fp > old_fp or fn > old_fn:
                worsened.append(doc_id)
        if worsened:
            changes[label] = sorted(worsened)
    failures = sorted(label for label, ids in changes.items() if len(ids) >= REGRESSION_LIMIT)
    return changes, failures
