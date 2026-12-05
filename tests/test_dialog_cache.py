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
    cache.put(key, "clean", ())
    clock.advance(8)
    assert cache.get(key, "clean") is not None
    clock.advance(11)
    assert cache.used > 0
    clock.advance(18)
    assert cache.get(key, "clean") is None
    assert cache.used == 0
    assert clock.scheduled is None


def test_byte_budget_evicts_lru_and_skips_oversize(monkeypatch):
    monkeypatch.setenv("PII_DIALOG_CACHE_BYTES", "9500")
    cache = DialogCache(Clock())
    texts = ["a" * 3000, "b" * 3000, "c" * 3000]
    keys = [cache.key(b"scope", s) for s in texts]
    for i in [0, 1]:
        assert cache.put(keys[i], texts[i], ()) is not None
    assert cache.get(keys[0], texts[0]) is not None
    cache.put(keys[2], texts[2], ())
    assert cache.get(keys[1], texts[1]) is None
    assert cache.get(keys[0], texts[0]) is not None
    big = "x" * 12000
    assert cache.put(cache.key(b"scope", big), big, ()) is None
    assert cache.used <= 9500


def test_repeated_completion_preserves_descendant_revision():
    cache = DialogCache(Clock())
    key = cache.key(b"scope", "reply", b"parent")
    first = cache.put(key, "reply", (("NAME", 0, 5),))
    repeated = cache.put(key, "reply", (("NAME", 0, 5),))
    assert repeated.revision == first.revision


def test_replacing_entry_after_neighbor_eviction_keeps_one_revision(monkeypatch):
    monkeypatch.setenv("PII_DIALOG_CACHE_TTL_SECONDS", "10")
    clock = Clock()
    cache = DialogCache(clock)
    left = "x" * 16 + "A" + "x" * 16
    right = left.replace("A", "B")
    key = cache.key(b"scope", left)
    cache.put(key, left, ())
    clock.advance(1)
    cache.put(key, right, ())
    clock.advance(10)
    updated = cache.put(key, right, (("NAME", 16, 17),))
    assert list(cache.entries.values()) == [updated]


def test_complete_document_is_compared_without_hashing_it():
    class Document(str):
        def __hash__(self):
            pytest.fail("hashed the entire document")
    cache = DialogCache(Clock())
    one = Document("x" * 500000 + "A" + "x" * 499999)
    two = Document(one.replace("A", "B"))
    key = cache.key(b"scope", one)
    assert cache.key(b"scope", two) == key
    cache.put(key, one, ())
    assert cache.get(key, two) is None
    assert cache.get(key, Document(str(one))) is not None
