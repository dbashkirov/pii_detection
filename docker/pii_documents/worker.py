"""One-shot synchronous parser. Exit on EOF or after writing the clean documents."""
from importlib import import_module
import json
import os
from pathlib import Path
import sys

from .contracts import Policy, Reject
from .pipeline import FORMATS


def send(**result):
    data = json.dumps(result, ensure_ascii=False).encode()
    sys.stdout.buffer.write(len(data).to_bytes(4, "big") + data)
    sys.stdout.buffer.flush()


def run():
    request = json.loads(sys.stdin.buffer.readline())
    policy = Policy(**request["policy"])
    if sys.platform == "linux":
        import resource
        resource.setrlimit(resource.RLIMIT_AS, (1024 << 20, 1024 << 20))
        resource.setrlimit(resource.RLIMIT_FSIZE, (policy.max_bytes, policy.max_bytes))
        resource.setrlimit(resource.RLIMIT_CPU, (45, 45))
    os.umask(0o077)
    documents, summary = [], []
    chars = elements = 0
    for filename, ext, output in request["files"]:
        source = Path(filename)
        with source.open("rb") as stream:
            prefix = stream.read(8)
        if FORMATS[ext] in ("text", "structured", "delimited", "markdown") and prefix.startswith(
                (b"%PDF-", b"PK\x03\x04", b"\x7fELF", b"\x89PNG")):
            raise Reject("invalid_text")
        handler = import_module("." + FORMATS[ext], __package__)
        doc = handler.read(source, ext, policy)
        chars += sum(map(len, doc.texts)) + max(0, len(doc.texts) - 1)
        elements += len(doc.texts) + doc.images + doc.removed
        if chars > policy.max_chars or elements > policy.max_elements:
            raise Reject("document_budget", 413)
        documents.append((doc, Path(output)))
        summary.append(dict(texts=doc.texts, images=doc.images, removed=doc.removed))
    send(documents=summary)
    values = json.loads(sys.stdin.buffer.readline())
    total = 0
    for (doc, path), protected in zip(documents, values, strict=True):
        doc.rebuild(protected, path)
        total += path.stat().st_size
        if total > policy.max_bytes:
            raise Reject("rebuilt_file_too_large", 413)
    send(ok=True)


if __name__ == "__main__":
    try:
        run()
    except Reject as error:
        send(error=error.reason, status=error.status)
    except MemoryError:
        send(error="document_memory_limit", status=413)
    except Exception:
        send(error="invalid_document", status=400)
