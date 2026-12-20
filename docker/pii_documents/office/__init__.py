"""Rebuild Office documents from reviewed content on a clean template."""
from pathlib import Path
from zipfile import ZipFile

from ..contracts import Document, Policy, Reject
from . import docx, pptx, xlsx
from .package import Package


def read(source: Path, ext: str, policy: Policy) -> Document:
    if source.stat().st_size > policy.max_bytes:
        raise Reject("document_too_large", 413)
    try:
        with ZipFile(source) as archive:
            package = Package(archive, ext, policy)
            write = {"docx": docx, "xlsx": xlsx, "pptx": pptx}[ext].parse(package)
            package.finish()
        return Document(package.texts, write, len(package.media), package.removed)
    except Reject:
        raise
    except Exception:
        raise Reject("invalid_office_document") from None
