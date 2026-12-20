"""Strict, non-executing reader for source code and text files."""
import codecs
import re
from pathlib import Path

from .contracts import Document, Policy, Reject


_BOMS = (
    (codecs.BOM_UTF8, "utf-8"),
    (codecs.BOM_UTF16_LE, "utf-16-le"),
    (codecs.BOM_UTF16_BE, "utf-16-be"),
)
_BINARY = re.compile(r"[\x00-\x08\x0b\x0e-\x1f\x7f-\x9f\ud800-\udfff]")
_EMBEDDED = re.compile(r"\bdata:[^,\s]{0,192}(?:;base64,|image/)", re.I)


def decode(source: Path, policy: Policy) -> tuple[str, bytes, str]:
    # Reject very large files before allocating multiple copies to decode them.
    if source.stat().st_size > min(policy.max_bytes, 4 * policy.max_chars + 3):
        raise Reject("document_too_large", 413)
    raw = source.read_bytes()
    bom, codec = next((p for p in _BOMS if raw.startswith(p[0])), (b"", "utf-8"))
    try:
        body = raw[len(bom):].decode(codec)
    except UnicodeError:
        raise Reject("invalid_text_encoding") from None
    if len(body) > policy.max_chars:
        raise Reject("document_too_large", 413)
    if _BINARY.search(body):
        raise Reject("binary_data")
    return body, bom, codec


def check_text(value: str):
    if _BINARY.search(value):
        raise Reject("binary_data")
    if _EMBEDDED.search(value):
        raise Reject("embedded_data")


def read(source: Path, ext: str, policy: Policy) -> Document:
    body, bom, codec = decode(source, policy)
    check_text(body)

    def write(values: list[str], output: Path):
        check_text(values[0])
        output.write_bytes(bom + values[0].encode(codec))

    return Document([body], write)
