"""One worker's bounded cache. Only digests and raw span coordinates live here."""
import asyncio
from collections import OrderedDict
import sys
import time


class FindingsCache:
    def __init__(self, max_bytes=32 << 20, ttl=900, clock=time.monotonic):
        self.max_bytes = max_bytes
        self.ttl = ttl
        self.clock = clock
        self.used = 0
        self.entries = OrderedDict()
        self.pending = {}

    def _evict(self):
        _, (_, _, size) = self.entries.popitem(last=False)
        self.used -= size

    async def get(self, key, analyze):
        lock = self.pending.setdefault(key, [asyncio.Lock(), 0])
        lock[1] += 1
        try:
            async with lock[0]:
                now = self.clock()
                while self.entries and next(iter(self.entries.values()))[0] <= now:
                    self._evict()
                entry = self.entries.get(key)
                if entry:
                    _, spans, size = entry
                    self.entries.move_to_end(key)
                    self.entries[key] = (now + self.ttl, spans, size)
                    return spans, True
                spans = await analyze()
                size = 512 + sys.getsizeof(key) + sys.getsizeof(spans) + sum(
                    sys.getsizeof(row) + sum(map(sys.getsizeof, row)) for row in spans)
                if self.ttl > 0 and size <= self.max_bytes:
                    while self.used + size > self.max_bytes:
                        self._evict()
                    self.entries[key] = (self.clock() + self.ttl, spans, size)
                    self.used += size
                return spans, False
        finally:
            lock[1] -= 1
            if not lock[1]:
                del self.pending[key]
