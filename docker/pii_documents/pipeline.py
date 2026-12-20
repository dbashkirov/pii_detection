"""Resolve formats and isolate each batch of untrusted parsers from the proxy process."""
import asyncio
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass
import json
import os
from pathlib import Path
import sys

from .contracts import Policy, Reject

_IMAGES = {"png", "jpg", "jpeg", "webp"}
_HANDLERS = {
    "text": "txt log env py js jsx ts tsx java go c cpp cc cxx h hpp cs rs rb php kt swift scala sql sh bash ps1 lua r pl css",
    "markdown": "md markdown rst",
    "structured": "json yaml yml xml ini toml",
    "delimited": "csv tsv",
    "office": "docx xlsx pptx",
    "pdf": "pdf",
    "images": "png jpg jpeg webp",
}
FORMATS = {ext: name for name, extensions in _HANDLERS.items() for ext in extensions.split()}
_OFFICE = "application/vnd.openxmlformats-officedocument."
MIME = {
    "docx": _OFFICE + "wordprocessingml.document",
    "xlsx": _OFFICE + "spreadsheetml.sheet",
    "pptx": _OFFICE + "presentationml.presentation",
    "pdf": "application/pdf", "csv": "text/csv", "tsv": "text/tab-separated-values",
    "md": "text/markdown", "json": "application/json", "xml": "application/xml",
    "yaml": "application/yaml", "yml": "application/yaml", "toml": "application/toml",
    "png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "webp": "image/webp",
}


def identify(filename, mime=None):
    if not isinstance(filename, str) or "." not in filename:
        raise Reject("missing_extension", 415)
    ext = filename.rsplit(".", 1)[-1].lower()
    if ext not in FORMATS:
        raise Reject("unsupported_format", 415)
    media = (mime or "").split(";", 1)[0].strip().lower()
    if media not in ("", "application/octet-stream", MIME.get(ext, "text/plain")):
        if FORMATS[ext] not in ("structured", "delimited", "text", "markdown") or not (
                media.startswith("text/") or media in ("application/javascript", "application/x-yaml")):
            raise Reject("mime_mismatch", 415)
    return ext


@dataclass
class Inventory:
    texts: list[str]
    images: int
    removed: int


async def _reply(proc):
    try:
        size = int.from_bytes(await proc.stdout.readexactly(4), "big")
        if not 0 < size <= 32_000_000:
            raise Reject("parser_response_limit", 413)
        result = json.loads(await proc.stdout.readexactly(size))
    except (asyncio.IncompleteReadError, ValueError):
        raise Reject("parser_failed") from None
    if "error" in result:
        raise Reject(result["error"], result["status"])
    return result


@dataclass
class Batch:
    documents: list[Inventory]
    process: asyncio.subprocess.Process
    paths: list[Path]

    async def rebuild(self, values):
        async with asyncio.timeout(30):
            self.process.stdin.write(json.dumps(values, ensure_ascii=False).encode() + b"\n")
            await self.process.stdin.drain()
            await _reply(self.process)
        return self.paths


@asynccontextmanager
async def inspect_files(files, policy, workdir, timeout=30):
    if not 1 <= len(files) <= 10 or sum(p.stat().st_size for p, _ in files) > policy.max_bytes:
        raise Reject("file_limit", 413)
    output = [workdir / f"rebuilt-{i}.{ext}" for i, (_, ext) in enumerate(files)]
    request = dict(policy=asdict(policy), files=[[str(src), ext, str(out)]
                    for (src, ext), out in zip(files, output, strict=True)])
    # Keep parser dependencies and provider credentials out of each other's process.
    env = {k: os.environ[k] for k in ("PATH", "SystemRoot", "TEMP", "TMP", "WINDIR") if k in os.environ}
    env["OPENBLAS_NUM_THREADS"] = "1"
    env["PYTHONPATH"] = os.pathsep.join((str(Path(__file__).resolve().parents[1]), "/opt/file-deps"))
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-B", "-m", "pii_documents.worker", env=env, cwd=workdir,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    try:
        async with asyncio.timeout(timeout):
            proc.stdin.write(json.dumps(request).encode() + b"\n")
            await proc.stdin.drain()
            result = await _reply(proc)
        yield Batch([Inventory(**doc) for doc in result["documents"]], proc, output)
    finally:
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
        await proc.wait()
