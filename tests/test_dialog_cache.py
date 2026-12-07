import asyncio
import weakref

import pytest

from docker.dialog_cache import DialogCache


class Clock:
    def __init__(self):
        self.now = 0
        self.scheduled = None

    def time(self):
        return self.now

    def call_at(self, deadline, callback):
        self.scheduled = (deadline, callback)
        return self.scheduled

    def advance(self, now):
        self.now = now
        while self.scheduled and self.scheduled[0] <= now:
            _, callback = self.scheduled
            self.scheduled = None
            callback()


def test_idle_ttl_releases_contents_after_last_use(monkeypatch):
    monkeypatch.setenv("PII_DIALOG_CACHE_TTL_SECONDS", "10")
    clock = Clock()
    cache = DialogCache(clock)
    key = cache.key(b"scope", "clean")
    cache.put(key, ())
    clock.advance(8)
    assert cache.get(key) is not None
    clock.advance(11)
    assert cache.used > 0
    clock.advance(18)
    assert cache.get(key) is None
    assert cache.used == 0
    assert clock.scheduled is None


def test_byte_budget_evicts_lru_and_skips_oversize(monkeypatch):
    monkeypatch.setenv("PII_DIALOG_CACHE_BYTES", "9500")
    cache = DialogCache(Clock())
    texts = ["a" * 3000, "b" * 3000, "c" * 3000]
    keys = [cache.key(b"scope", s) for s in texts]
    for i in [0, 1]:
        assert cache.put(keys[i], ()) is not None
    assert cache.get(keys[0]) is not None
    cache.put(keys[2], ())
    assert cache.get(keys[1]) is None
    assert cache.get(keys[0]) is not None
    big = "x" * 12000
    assert cache.put(cache.key(b"scope", big), ()) is None
    assert cache.used <= 9500


def test_repeated_completion_preserves_descendant_revision():
    cache = DialogCache(Clock())
    key = cache.key(b"scope", "reply", b"parent")
    first = cache.put(key, (("NAME", 0, 5),))
    repeated = cache.put(key, (("NAME", 0, 5),))
    assert repeated.revision == first.revision


def test_replacing_entry_after_neighbor_eviction_keeps_one_revision(monkeypatch):
    monkeypatch.setenv("PII_DIALOG_CACHE_TTL_SECONDS", "10")
    clock = Clock()
    cache = DialogCache(clock)
    left = "x" * 16 + "A" + "x" * 16
    right = left.replace("A", "B")
    cache.put(cache.key(b"scope", left), ())
    clock.advance(1)
    key = cache.key(b"scope", right)
    cache.put(key, ())
    clock.advance(10)
    updated = cache.put(key, (("NAME", 16, 17),))
    assert list(cache.entries.values()) == [updated]


def test_five_equal_length_edits_with_colliding_hashes_remain_independent():
    class Collision(str):
        def __hash__(self):
            return 7

    cache = DialogCache(Clock())
    texts = [Collision("x" * 16 + str(i) + "z" * 16) for i in range(5)]
    for i, text in enumerate(texts):
        cache.put(cache.key(b"scope", text), (("NAME", i, i + 1),))
    for i, text in enumerate(texts):
        copy = Collision(text)
        entry = cache.get(cache.key(b"scope", copy))
        assert entry is not None
        assert entry.spans == (("NAME", i, i + 1),)


def test_replacing_equal_key_releases_previous_source_string():
    class Document(str):
        pass

    cache = DialogCache(Clock())
    old = Document("x" * 1000000)
    ref = weakref.ref(old)
    cache.put(cache.key(b"scope", old), ())
    new = Document(old)
    cache.put(cache.key(b"scope", new), (("NAME", 0, 4),))
    del old
    assert ref() is None


def test_oversize_replacement_invalidates_previous_clean_result(monkeypatch):
    monkeypatch.setenv("PII_DIALOG_CACHE_BYTES", "2048")
    cache = DialogCache(Clock())
    text = "a " * 100
    key = cache.key(b"scope", text)
    assert cache.put(key, ()) is not None
    spans = tuple(("NAME", i, i + 1) for i in range(0, 200, 2))
    assert cache.put(key, spans) is None
    assert cache.get(key) is None
    assert cache.used == 0


def test_unrelated_edits_fill_independently_and_cancellation_releases_waiters():
    async def exercise():
        cache = DialogCache(Clock())
        first = cache.key(b"scope", "x" * 16 + "A" + "y" * 16)
        edited = cache.key(b"scope", "x" * 16 + "B" + "y" * 16)
        async def fill(key):
            async with cache.filling(key):
                return True

        async with cache.filling(first):
            other = asyncio.create_task(fill(edited))
            waiter = asyncio.create_task(fill(first))
            await asyncio.sleep(0)
            waiter.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiter
            assert other.done(), "unrelated edit blocked by the first fill"
            assert await other
        assert not cache.pending
        assert await fill(first)

    asyncio.run(exercise())
