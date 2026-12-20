"""Private local uploads. A live file ID is independent of the detection cache."""
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
import os
import secrets
import shutil
import sqlite3
import time

from .contracts import Reject


@dataclass(frozen=True)
class Stored:
    path: Path
    ext: str
    size: int
    created: int
    generated: bool


class FileStore:
    def __init__(self, root, max_bytes=500_000_000, ttl=3600, clock=time.time):
        self.root = Path(root)
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.max_bytes, self.ttl, self.clock = max_bytes, ttl, clock
        with self.transaction() as con:
            con.execute("""CREATE TABLE IF NOT EXISTS files (
                id TEXT PRIMARY KEY, owner TEXT, ext TEXT, size INTEGER,
                created INTEGER, generated INTEGER)""")
            con.execute("CREATE INDEX IF NOT EXISTS file_age ON files(created)")
            con.execute("CREATE INDEX IF NOT EXISTS file_owner ON files(owner)")
            ids = {x[0] for x in con.execute("SELECT id FROM files")}
            for path in self.root.glob("file-*"):
                if path.name not in ids:
                    path.unlink(missing_ok=True)
        self.expire()

    @contextmanager
    def transaction(self):
        con = sqlite3.connect(self.root / "index.sqlite")
        try:
            with con:
                con.execute("BEGIN IMMEDIATE")
                yield con
        finally:
            con.close()

    def expire(self):
        with self.transaction() as con:
            expired = self.clock() - self.ttl
            for fid, in con.execute("SELECT id FROM files WHERE created <= ?", (expired,)):
                (self.root / fid).unlink(missing_ok=True)
            con.execute("DELETE FROM files WHERE created <= ?", (expired,))

    def put(self, owner, source, ext, generated=False):
        self.expire()
        fid = "file-" + secrets.token_hex(20)
        size = source.stat().st_size
        with self.transaction() as con:
            used, count = con.execute("SELECT coalesce(sum(size),0), count(*) FROM files").fetchone()
            personal, = con.execute("SELECT coalesce(sum(size),0) FROM files WHERE owner=?", (owner,)).fetchone()
            if used + size > self.max_bytes or personal + size > min(self.max_bytes, 250_000_000) or count >= 2000:
                raise Reject("file_quota", 413)
            dest = self.root / fid
            try:
                with source.open("rb") as src, open(os.open(dest, os.O_CREAT | os.O_EXCL | os.O_WRONLY |
                                                         getattr(os, "O_BINARY", 0), 0o600), "wb") as target:
                    shutil.copyfileobj(src, target)
                con.execute("INSERT INTO files VALUES (?,?,?,?,?,?)",
                            (fid, owner, ext, size, int(self.clock()), int(generated)))
            except BaseException:
                dest.unlink(missing_ok=True)
                raise
        return fid

    def lookup(self, owner, fid):
        with self.transaction() as con:
            row = con.execute("""SELECT ext,size,created,generated FROM files
                                 WHERE owner=? AND id=? AND created>?""",
                              (owner, fid, self.clock() - self.ttl)).fetchone()
        if row is None or not (self.root / fid).is_file():
            raise Reject("file_not_found", 404)
        return Stored(self.root / fid, *row)

    def delete(self, owner, fid):
        with self.transaction() as con:
            if not con.execute("DELETE FROM files WHERE owner=? AND id=?", (owner, fid)).rowcount:
                raise Reject("file_not_found", 404)
            (self.root / fid).unlink(missing_ok=True)
