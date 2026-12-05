import json
import os
from collections import Counter, defaultdict
from pathlib import Path

import pyarrow.parquet as pq

from benchmark import REGRESSION_LIMIT, correct_card_checksums, measure_document, regressions_by_class
from pii_detector import HybridPIIDetector


def test_detection_quality_on_pii_bench(model_path, benchmark_path):
    detector = HybridPIIDetector(model_path)
    totals = defaultdict(Counter)
    errors = defaultdict(dict)
    for split, expected_rows in (("domain", 900), ("entity", 910)):
        path = Path(benchmark_path) / "data" / f"{split}-00000-of-00001.parquet"
        rows = pq.read_table(path).to_pylist()
        assert len({row["id"] for row in rows}) == len(rows) == expected_rows
        for row in rows:
            text = correct_card_checksums(row["text"], row["entities"])
            gold = [(e["type"], text[e["start"]:e["end"]]) for e in row["entities"]]
            predictions = [(r.entity_type, text[r.start:r.end]) for r in detector.analyze(text)]
            for label, (tp, fp, fn) in measure_document(gold, predictions).items():
                totals[label].update(tp=tp, fp=fp, fn=fn)
                if fp or fn:
                    errors[label][f"{split}/{row['id']}"] = (fp, fn)

    baseline = json.loads(Path(__file__).with_name("pii_bench_baseline.json").read_text())
    changes, failures = regressions_by_class(baseline, errors)
    lines = ["### pii-bench · 1810 texts", "", "| Class | TP | FP | FN | Precision | Recall | F1 | Regressed texts |",
             "|---|---:|---:|---:|---:|---:|---:|---:|"]
    for label, counts in sorted(totals.items()):
        tp, fp, fn = counts["tp"], counts["fp"], counts["fn"]
        precision = tp / (tp + fp) if tp + fp else 0
        recall = tp / (tp + fn) if tp + fn else 0
        f1 = 2 * tp / (2 * tp + fp + fn)
        lines.append(f"| {label} | {tp} | {fp} | {fn} | {precision:.4f} | {recall:.4f} | "
                     f"{f1:.4f} | {len(changes.get(label, []))} |")
    for label, doc_ids in sorted(changes.items()):
        lines.append(f"\n{label}: {', '.join(doc_ids)}")
    report = "\n".join(lines)
    print("\n" + report)
    if "GITHUB_STEP_SUMMARY" in os.environ:
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as summary:
            print(report, file=summary)
    assert not failures, f"At least {REGRESSION_LIMIT} regressed texts for: {', '.join(failures)}"
