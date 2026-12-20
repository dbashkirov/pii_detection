import asyncio
from pathlib import Path

import pytest

from docker.pii_documents.contracts import Policy, Reject
from docker.pii_documents.pipeline import inspect_files, identify
from docker.pii_documents.cache import FindingsCache
from docker.pii_documents.storage import FileStore


def test_isolated_handler_rebuild(tmp_path):
    original = tmp_path / "source"
    original.write_text("test@example.org", encoding="utf-8")
    async def run():
        async with inspect_files([(original, "txt")], Policy(), tmp_path) as batch:
            assert batch.documents[0].texts == ["test@example.org"]
            result, = await batch.rebuild([["<EMAIL_1>"]])
            assert result.read_text(encoding="utf-8") == "<EMAIL_1>"
    asyncio.run(run())
    assert original.read_text() == "test@example.org"


@pytest.mark.parametrize("filename, mime", [
    ("a.exe", "text/plain"), ("a.txt", "image/jpeg"), ("a.pdf", "text/plain"),
    ("x.html", "text/html"), ("a.zip", "application/zip")])
def test_conflicting_format_or_mime(filename, mime):
    with pytest.raises(Reject):
        identify(filename, mime)


def test_same_document_has_no_duplicate_analysis_and_errors_are_not_cached():
    async def run():
        cache = FindingsCache(max_bytes=4096, ttl=20)
        calls = []
        async def analyze():
            calls.append(1)
            await asyncio.sleep(.01)
            return ((0, "NAME", 1, 5),)
        async def failed():
            raise Reject("failed")
        with pytest.raises(Reject):
            await cache.get(b"first", failed)
        results = await asyncio.gather(*(cache.get(b"first", analyze) for _ in range(4)))
        assert [x[1] for x in results].count(False) == 1
        await cache.get(b"other", analyze)
        assert len(calls) == 2
        for i in range(40):
            await cache.get(str(i).encode(), analyze)
        assert not (await cache.get(b"first", analyze))[1]
        assert cache.used <= 4096 and not cache.pending
    asyncio.run(run())


def test_disk_store_owner_expiry_deletion_and_quota(tmp_path):
    now = [0]
    root = tmp_path / "files"
    source = tmp_path / "source"
    source.write_bytes(b"hello")
    files = FileStore(root, max_bytes=8, ttl=15, clock=lambda: now[0])
    fid = files.put("alice", source, "txt")
    assert files.lookup("alice", fid).path.read_bytes() == b"hello"
    for wrong_owner, key in [("bob", fid), ("alice", "../source")]:
        with pytest.raises(Reject):
            files.lookup(wrong_owner, key)
    with pytest.raises(Reject):
        files.put("alice", source, "txt")
    now[0] = 16
    with pytest.raises(Reject):
        files.lookup("alice", fid)
    fid = files.put("alice", source, "txt")
    files.delete("alice", fid)
    with pytest.raises(Reject):
        files.lookup("alice", fid)
    assert not list(root.glob("file-*"))
