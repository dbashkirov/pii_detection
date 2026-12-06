"""Bounded in-process store for exact, completed Presidio transformations."""
import asyncio
import math
import os
import secrets
import sys
from collections import OrderedDict
from contextlib import asynccontextmanager
from dataclasses import dataclass


_cache = None


def process_cache():
    # LiteLLM may load the custom hook module again when constructing a sibling
    # callback. Both callbacks import this same store.
    global _cache
    loop = asyncio.get_running_loop()
    if _cache is None or _cache.loop.is_closed():
        _cache = DialogCache(loop)
    if _cache.loop is loop and _cache.ttl and _cache.limit:
        return _cache
    return None


@dataclass(slots=True)
class Entry:
    text: str
    spans: tuple
    revision: int
    weight: int
    expires: float
    rendered: str | None
    bindings: tuple
    ambiguous: bool = False
    bank_mask: int | None = None
    has_markers: bool | None = None
    receipt: bool = False


class DialogCache:
    def __init__(self, loop):
        self.loop = loop
        self.limit = int(os.getenv("PII_DIALOG_CACHE_BYTES", 32 << 20))
        self.ttl = float(os.getenv("PII_DIALOG_CACHE_TTL_SECONDS", 900))
        if self.limit < 0 or self.ttl < 0 or not math.isfinite(self.ttl):
            raise ValueError("Invalid dialog cache limits")
        self.used = 0
        self.entries = OrderedDict()
        self.pending = {}
        self.timer = None
        self.serial = 0
        self.root = secrets.token_bytes(16)
        self.system_template = os.getenv("PII_TRUSTED_SYSTEM_PROMPT") or None

    @staticmethod
    def key(namespace, text, parent=None):
        return (namespace, parent, text)

    def drop_oldest(self):
        _, old = self.entries.popitem(last=False)
        self.used -= old.weight

    def expire(self):
        self.timer = None
        now = self.loop.time()
        while self.entries:
            first = next(iter(self.entries.values()))
            if first.expires > now:
                self.timer = self.loop.call_at(first.expires, self.expire)
                break
            self.drop_oldest()

    def get(self, key):
        now = self.loop.time()
        item = self.entries.get(key)
        if item is None or item.expires <= now:
            return None
        item.expires = now + self.ttl
        self.entries.move_to_end(key)
        return item

    def put(self, key, spans, rendered=None, bindings=()):
        existing = self.get(key)
        if existing is not None and existing.spans == spans:
            return existing
        # Remove the old key object as well, even if its replacement cannot fit.
        old = self.entries.pop(key, None)
        if old is not None:
            self.used -= old.weight
        text = key[2]
        # Charge retained strings and nested span coordinates as well as an
        # allowance for the LRU node, key tuple and entry objects.
        weight = (640 + sum(sys.getsizeof(x) for x in key)
                  + sys.getsizeof(spans)
                  + sum(sys.getsizeof(s) + sum(map(sys.getsizeof, s)) for s in spans))
        if weight > self.limit or self.ttl == 0:
            return None
        if rendered is not None:
            extra = ((0 if rendered is text else sys.getsizeof(rendered)) + sys.getsizeof(bindings)
                     + sum(sys.getsizeof(b) + sum(map(sys.getsizeof, b))
                           + getattr(b[3], "retained_bytes", 0) for b in bindings))
            if weight + extra <= self.limit:
                weight += extra
            else:
                rendered, bindings = None, ()
        while self.used + weight > self.limit:
            self.drop_oldest()
        self.serial += 1
        entry = Entry(text, spans, self.serial, weight, self.loop.time() + self.ttl, rendered, bindings)
        self.entries[key] = entry
        self.used += weight
        if self.timer is None:
            self.timer = self.loop.call_at(entry.expires, self.expire)
        return entry

    @asynccontextmanager
    async def filling(self, key):
        lock, users = self.pending.get(key, (None, 0))
        if lock is None:
            lock = asyncio.Lock()
        self.pending[key] = lock, users + 1
        try:
            async with lock:
                yield
        finally:
            # Keep the same lock while current waiters are taking their turn.
            _, users = self.pending[key]
            if users == 1:
                del self.pending[key]
            else:
                self.pending[key] = lock, users - 1
