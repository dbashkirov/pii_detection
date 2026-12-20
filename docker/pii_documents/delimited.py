"""CSV / TSV adapters keep quoted fields, never inject formulas into the output."""
import csv
import io
import re
from pathlib import Path

from .contracts import Document, Policy, Reject
from .text import check_text, decode


def _separator(body: str, ext: str) -> str:
    if ext == "tsv":
        return "\t"
    # Determine the delimiter from whole fields rather than separator counts
    # in quoted values. The first record may span several physical lines.
    def width(delimiter):
        rows = csv.reader(io.StringIO(body, newline=""), delimiter=delimiter)
        return len(next(rows, []))

    return max((",", ";", "\t"), key=width)


def _safe_cell(value: str) -> str:
    check_text(value)
    clean = value.lstrip()
    if clean.startswith(("=", "+", "-", "@", "＝", "＋", "－", "＠")):
        if not re.fullmatch(r"[+-][0-9]+(?:[.,][0-9]+)?", clean):
            raise Reject("csv_formula")
    return value


def read(source: Path, ext: str, policy: Policy) -> Document:
    body, bom, codec = decode(source, policy)
    check_text(body)
    texts = []
    prefixes = []
    sizes = []
    total = 0
    try:
        delimiter = _separator(body, ext)
        for row in csv.reader(io.StringIO(body, newline=""), delimiter=delimiter, strict=True):
            if len(texts) + len(row) > policy.max_elements or len(sizes) >= policy.max_elements:
                raise Reject("too_many_cells", 413)
            for index, cell in enumerate(row):
                prefix = prefixes[index] if index < len(prefixes) else ""
                suffix = '"' if prefix else ""
                total += len(prefix) + len(cell) + len(suffix)
                if total > policy.max_chars:
                    raise Reject("document_too_large", 413)
                texts.append(prefix + cell + suffix)
            if not sizes:
                prefixes = [v + ': "' if 0 < len(v) <= 64 and v.isidentifier() else "" for v in row]
            sizes.append(len(row))
    except csv.Error:
        raise Reject("invalid_csv") from None

    def write(values: list[str], output: Path):
        rows = io.StringIO(newline="")
        writer = csv.writer(rows, delimiter=delimiter)
        items = iter(values)
        for number, size in enumerate(sizes):
            row = []
            for i in range(size):
                value = next(items)
                prefix = prefixes[i] if number and i < len(prefixes) else ""
                if prefix:
                    if not value.startswith(prefix) or not value.endswith('"') or len(value) <= len(prefix):
                        raise Reject("changed_cell_context")
                    value = value[len(prefix):-1]
                row.append(_safe_cell(value))
            writer.writerow(row)
        output.write_bytes(bom + rows.getvalue().encode(codec))

    return Document(texts, write)
