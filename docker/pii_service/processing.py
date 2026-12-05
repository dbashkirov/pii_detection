"""Bound resource use before parsing JSON and while running the synchronous detector."""
import asyncio
import math
import os
from contextlib import asynccontextmanager

from fastapi import HTTPException, Request
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers
from starlette.responses import JSONResponse


class Processing:
    def __init__(self):
        self.window = int(os.getenv("PII_WINDOW_CHARS", 12000))
        self.overlap = int(os.getenv("PII_OVERLAP_CHARS", 1024))
        self.body_limit = int(os.getenv("PII_MAX_BODY_BYTES", 16 << 20))
        self.byte_budget = int(os.getenv("PII_MAX_INFLIGHT_BYTES", 32 << 20))
        active = int(os.getenv("PII_MAX_ACTIVE", 1))
        queued = int(os.getenv("PII_MAX_QUEUED", 4))
        self.queue_timeout = float(os.getenv("PII_QUEUE_TIMEOUT_SECONDS", 60))
        if not (0 < self.overlap < self.window and 0 < self.body_limit <= self.byte_budget
                and active > 0 and queued >= 0 and 0 < self.queue_timeout < math.inf):
            raise ValueError("Invalid PII service resource limits")
        self.request_limit = active + queued
        self.slots = asyncio.Semaphore(active)
        self.admitted = 0
        self.reserved = 0

    @asynccontextmanager
    async def slot(self, request: Request):
        # Keep a single place in the FIFO semaphore while checking for a departed client.
        waiter = asyncio.create_task(self.slots.acquire())
        deadline = asyncio.get_running_loop().time() + self.queue_timeout
        try:
            while not waiter.done():
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    raise HTTPException(503, "PII queue timed out")
                await asyncio.wait({waiter}, timeout=min(remaining, 0.1))
                if await request.is_disconnected():
                    raise HTTPException(499, "Client disconnected")
            await waiter
            yield
        finally:
            if waiter.done() and not waiter.cancelled() and waiter.exception() is None:
                self.slots.release()
            else:
                waiter.cancel()

    def windows(self, text):
        """Yield (core start, core end, context start, context end) at word boundaries."""
        core = 0
        size = len(text)
        while core < size:
            end = min(core + self.window, size)
            while end < size and end > core and not (text[end].isspace() or text[end - 1].isspace()):
                end -= 1
            if end == core:
                raise HTTPException(413, "Unbroken text exceeds the PII window")
            left = max(0, core - self.overlap)
            while left > 0 and left < core and not (text[left - 1].isspace() or text[left].isspace()):
                left += 1
            right = min(size, end + self.overlap)
            while right < size and right > end and not (text[right - 1].isspace() or text[right].isspace()):
                right -= 1
            yield core, end, left, right
            core = end

    async def analyze(self, request, detector, text, language):
        results = []
        for core, end, left, right in self.windows(text):
            if await request.is_disconnected():
                raise HTTPException(499, "Client disconnected")
            findings = await run_in_threadpool(detector.analyze, text[left:right], language=language)
            for span in findings:
                start = left + span.start
                if start < end and left + span.end > core:
                    span.start = start
                    span.end += left
                    results.append(span)
        if await request.is_disconnected():
            raise HTTPException(499, "Client disconnected")
        if len(text) <= self.window:
            return results
        # A mention crossing a seam can be recognized by either window. For
        # nested findings of the same type keep the complete original range.
        results.sort(key=lambda r: (r.start, -r.end, -r.score))
        merged = []
        furthest_end = {}
        for span in results:
            if span.end > furthest_end.get(span.entity_type, -1):
                merged.append(span)
                furthest_end[span.entity_type] = span.end
        return merged


class AdmissionMiddleware:
    """Reserve input capacity before FastAPI reads or deserializes a request body."""
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["path"] not in ("/analyze", "/anonymize"):
            return await self.app(scope, receive, send)
        limits = scope["app"].state.processing
        length = Headers(scope=scope).get("content-length")
        try:
            reserved = limits.body_limit if length is None else int(length)
            if reserved < 0:
                raise ValueError
        except ValueError:
            return await JSONResponse({"detail": "Invalid Content-Length"}, 400)(scope, receive, send)
        if reserved > limits.body_limit:
            return await JSONResponse({"detail": "PII request body too large"}, 413)(scope, receive, send)
        if limits.admitted >= limits.request_limit or limits.reserved + reserved > limits.byte_budget:
            return await JSONResponse({"detail": "PII service is busy"}, 503)(scope, receive, send)

        limits.admitted += 1
        limits.reserved += reserved
        received = 0

        async def limited_receive():
            nonlocal received
            event = await receive()
            received += len(event.get("body", b""))
            if received > reserved:
                raise HTTPException(413, "PII request body too large")
            return event

        try:
            await self.app(scope, limited_receive, send)
        finally:
            limits.reserved -= reserved
            limits.admitted -= 1
