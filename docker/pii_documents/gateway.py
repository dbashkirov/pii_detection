"""Apply the dialog policy to file contents. Never forward the source envelope."""
import asyncio
import hashlib
import logging
import os
from pathlib import Path
import tempfile
import time

from dialog_names import bank_words, replacements
from fastapi import HTTPException

from .cache import FindingsCache
from .contracts import Policy, Reject
from .pipeline import FORMATS, inspect_files
from .routes import checked, principal
from .storage import FileStore
from .transport import collect, delivery_text, encode, inline, retrieve

log = logging.getLogger("pii.files")


def get(obj, name):
    return obj.get(name) if isinstance(obj, dict) else getattr(obj, name, None)


def set_field(obj, name, value):
    if isinstance(obj, dict):
        obj[name] = value
    else:
        setattr(obj, name, value)


def has_files(data):
    if "input" in data and any(get(tool, "type") == "code_interpreter" for tool in data.get("tools") or ()):
        return True
    for key in ("messages", "input"):
        messages = data.get(key)
        if isinstance(messages, list):
            for message in messages:
                content = get(message, "content")
                if isinstance(content, list) and any(
                        get(p, "type") in ("file", "input_file", "image_url", "input_image", "document")
                        or get(p, "file") is not None for p in content):
                    return True
    return False


def check_stream(chunk):
    for choice in get(chunk, "choices") or ():
        delta = get(choice, "delta")
        if (get(delta, "images") or get(delta, "file") or get(delta, "files")
                or isinstance(get(delta, "content"), list)
                or any(get(note, "file_id") for note in get(delta, "annotations") or ())):
            log.warning("pii_file denied=stream_attachment")
            raise HTTPException(400, "stream_attachment")


async def checked_stream(response):
    async for chunk in response:
        check_stream(chunk)
        yield chunk


def fingerprint(owner, ext, blocks):
    digest = hashlib.sha256((owner + ":" + ext).encode())
    for block in blocks:
        raw = block.encode()
        digest.update(len(raw).to_bytes(4, "big"))
        digest.update(raw)
    return digest.digest()


def output_text(text, spans, tokens, guard, context):
    # Restore only aliases from the request. New labels in this reply must
    # never pass through the dialog's reverse mapping a second time.
    parts = []
    end = 0
    known = list(replacements(text, tokens)) if tokens else []
    index = 0
    for start, stop, _, original in [*known, (len(text), len(text), None, "")]:
        local = []
        while index < len(spans) and spans[index][1] < stop:
            kind, a, b = spans[index]
            if a < start:
                local.append((kind, a - end, min(b, start) - end))
            if b > stop:
                spans[index] = (kind, stop, b)
                break
            index += 1
        parts.extend((guard._render(text[end:start], local, context, {}), original))
        end = stop
    return "".join(parts)


class FileGateway:
    def __init__(self, guard):
        self.guard = guard
        self.policy = Policy(images=os.getenv("PII_FILE_IMAGES", "block"),
                             unsupported_content=os.getenv("PII_FILE_UNSUPPORTED", "block"),
                             max_chars=int(os.getenv("PII_MAX_NEW_CHARS", "2000000")))
        self.native = os.getenv("PII_FILE_DELIVERY", "text") == "file"
        self.cache = FindingsCache()
        self._store = None
        self.cleanup = None
        self.slots = asyncio.Semaphore(2)

    @property
    def store(self):
        if self._store is None:
            self._store = FileStore(os.getenv("PII_FILE_STORE", "/tmp/pii-files"))
            self.cleanup = asyncio.create_task(self._expire())
        return self._store

    async def _expire(self):
        while True:
            await asyncio.sleep(60)
            try:
                await asyncio.to_thread(self._store.expire)
            except Exception:
                log.error("pii_file cleanup_failed")

    async def detections(self, blocks):
        from litellm.proxy.guardrails.guardrail_hooks.presidio import _analyze_items, _resolve_overlapping_spans
        text = "\n".join(blocks)
        if not text.strip():
            return ()
        # Ignore client overrides: the deployment's analyzer configuration is
        # shared by upload, chat, responses and generated files.
        raw = await self.guard.analyze_text(text=text, presidio_config=None, request_data={})
        if not isinstance(raw, list):
            raise Reject("invalid_analyzer_result", 503)
        results = self.guard.filter_analyze_results_by_score(analyze_results=raw)
        for obj in results:
            if not 0 <= obj["start"] < obj["end"] <= len(text):
                raise Reject("invalid_analyzer_span", 503)
            if self.guard.pii_entities_config.get(obj["entity_type"]) == "BLOCK":
                raise Reject("blocked_entity")
        found = []
        index = offset = 0
        for match in _resolve_overlapping_spans(_analyze_items(results)):
            while index < len(blocks) and offset < match.end:
                end = offset + len(blocks[index])
                a, b = max(offset, match.start), min(end, match.end)
                if a < b:
                    found.append((index, match.entity_type, a-offset, b-offset))
                if end >= match.end:
                    break
                index += 1
                offset = end + 1
        return tuple(found)

    async def process(self, files, work, owner, data, action, prompts=()):
        guard = self.guard
        tokens = guard._tokens(data)
        context = {} if action == "output" else data
        book = guard._tokens(context).names
        started = time.monotonic()
        async with self.slots, inspect_files(files, self.policy, work) as batch:
            prepared = []
            for doc, (_, ext) in zip(batch.documents, files, strict=True):
                key = fingerprint(owner, ext, doc.texts)
                spans, hit = await self.cache.get(key, lambda: self.detections(doc.texts))
                by_block = {}
                for i, kind, a, b in spans:
                    if guard.pii_entities_config.get(kind) == "BLOCK":
                        raise Reject("blocked_entity")
                    by_block.setdefault(i, []).append((kind, a, b))
                prepared.append((doc, by_block))
                log.warning("pii_file action=%s format=%s image_policy=%s images=%d removed=%d cache_hit=%s",
                            action, ext, self.policy.images, doc.images, doc.removed, hit)
                if book is not None:
                    for text in doc.texts:
                        book.reserved |= bank_words(text)
                        book.reserve_markers(text)
            if book is not None:
                for obj, field in prompts:
                    book.reserved |= bank_words(obj[field])
                    book.reserve_markers(obj[field])
            values = []
            for doc, by_block in prepared:
                row = []
                for i, text in enumerate(doc.texts):
                    spans = by_block.get(i, [])
                    if action == "output":
                        row.append(output_text(text, spans, tokens, guard, context))
                    else:
                        row.append(guard._render(text, spans, data, {}))
                values.append(row)
            if action == "input":
                request = {"texts": [obj[field] for obj, field in prompts]}
                args = guard._tool_arguments(data.get("messages") or [])
                masked = await guard._dialog_with_arguments(request, data, args, None)
                for (obj, field), value in zip(prompts, masked["texts"], strict=True):
                    obj[field] = value
                if book is not None and book.sources:
                    for row, (doc, by_block) in zip(values, prepared):
                        for i, text in enumerate(doc.texts):
                            row[i] = guard._supplement(text, row[i], by_block.get(i, ()), data, {})
            paths = await batch.rebuild(values)
            log.info("pii_file rebuilt=%d ms=%d", len(paths), (time.monotonic()-started)*1000)
            return list(zip(paths, values, batch.documents, strict=True))

    async def request(self, data, auth, responses):
        async with checked("input"):
            owner = principal(auth)
            prompts, parts = collect(data, responses)
            if not parts:
                masked = await self.guard._dialog_input(
                    {"texts": [obj[field] for obj, field in prompts]}, data, None)
                for (obj, field), value in zip(prompts, masked["texts"], strict=True):
                    obj[field] = value
                return data
            with tempfile.TemporaryDirectory() as directory:
                work = Path(directory)
                files = []
                left = self.policy.max_bytes
                for i, (content, index, item) in enumerate(parts):
                    if "file_id" in item:
                        stored = await asyncio.to_thread(self.store.lookup, owner, item["file_id"])
                        file = (stored.path, stored.ext)
                    else:
                        file = await asyncio.to_thread(inline, item, work / str(i), left)
                    if content[index]["type"] in ("image_url", "input_image") and FORMATS[file[1]] != "images":
                        raise Reject("invalid_image_source")
                    left -= file[0].stat().st_size
                    if left < 0:
                        raise Reject("file_limit", 413)
                    files.append(file)
                results = await self.process(files, work, owner, data, "input", prompts)
                for (content, i, _), (path, values, doc), (_, ext) in zip(parts, results, files, strict=True):
                    if FORMATS[ext] == "images":
                        url = await asyncio.to_thread(encode, path, ext)
                        part = dict(type="input_image", image_url=url) if responses else dict(
                            type="image_url", image_url={"url": url})
                    elif self.native or (doc.images and self.policy.images == "allow"):
                        item = dict(filename="document." + ext, file_data=await asyncio.to_thread(encode, path, ext))
                        part = dict(type="input_file", **item) if responses else dict(type="file", file=item)
                    else:
                        part = dict(type="input_text" if responses else "text",
                                    text=await asyncio.to_thread(delivery_text, path, ext, values))
                    content[i] = part
                return data

    async def reply(self, data, auth, response):
        entries = []
        messages = [get(c, "message") for c in get(response, "choices") or ()]
        messages.extend(get(response, "output") or ())
        for message in messages:
            if (get(message, "images") or get(message, "files") or get(message, "file")
                    or any(get(out, "type") != "logs" for out in get(message, "outputs") or ()) or
                    get(message, "type") == "image_generation_call"):
                raise HTTPException(400, "unsupported_output_media")
            content = get(message, "content")
            for part in content if isinstance(content, list) else ():
                if get(part, "type") in ("image", "output_image", "image_url") or get(part, "file_url"):
                    raise HTTPException(400, "unsupported_output_media")
                if get(part, "type") in ("file", "output_file"):
                    nested = get(part, "file")
                    if nested is not None:
                        fields = part if isinstance(part, dict) else part.model_dump(exclude_none=True)
                        if set(fields) - {"type", "file"}:
                            raise HTTPException(400, "ambiguous_output_file")
                    entries.append(nested if nested is not None else part)
                elif get(part, "file_data") or get(part, "file_id") or get(part, "file"):
                    raise HTTPException(400, "unknown_output_file")
                for note in get(part, "annotations") or ():
                    if get(note, "file_id"):
                        entries.append(note)
            for note in get(message, "annotations") or ():
                if get(note, "file_id"):
                    entries.append(note)
        if not entries:
            return
        async with checked("output"), asyncio.timeout(120):
            owner = principal(auth)
            if len(entries) > 10:
                raise Reject("file_limit", 413)
            with tempfile.TemporaryDirectory() as directory:
                work = Path(directory)
                files = []
                left = self.policy.max_bytes
                for i, obj in enumerate(entries):
                    item = obj if isinstance(obj, dict) else obj.model_dump(exclude_none=True)
                    if (set(item) - {"type", "file_id", "file_data", "filename", "container_id",
                                     "start_index", "end_index", "index"}
                            or ("file_id" in item) == ("file_data" in item)):
                        raise Reject("ambiguous_output_file")
                    if item.get("file_id"):
                        file = await retrieve(item, work / str(i), left)
                    else:
                        file = await asyncio.to_thread(inline, item, work / str(i), left)
                    left -= file[0].stat().st_size
                    files.append(file)
                results = await self.process(files, work, owner, data, "output")
                for obj, (path, _, _), (_, ext) in zip(entries, results, files, strict=True):
                    if get(obj, "file_id"):
                        fid = await asyncio.to_thread(self.store.put, owner, path, ext, True)
                        set_field(obj, "file_id", fid)
                        if get(obj, "container_id"):
                            set_field(obj, "container_id", "local")
                    else:
                        set_field(obj, "file_data", await asyncio.to_thread(encode, path, ext))
                    set_field(obj, "filename", "document." + ext)
