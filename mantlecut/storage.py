import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

from .errors import Rejected

SCHEMA_VERSION = 2

_MIGRATION_TABLES = """
CREATE TABLE IF NOT EXISTS migrations (
    id INTEGER PRIMARY KEY,
    slug TEXT NOT NULL REFERENCES channels(slug),
    title TEXT NOT NULL,
    old_key TEXT NOT NULL,
    new_key TEXT NOT NULL,
    stage TEXT NOT NULL CHECK (stage IN ('planned', 'in_progress', 'completed', 'aborted')),
    plan TEXT NOT NULL,
    created_ms INTEGER NOT NULL,
    updated_ms INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS migrations_by_channel ON migrations(slug, id DESC);
CREATE TABLE IF NOT EXISTS migration_batches (
    id INTEGER PRIMARY KEY,
    migration INTEGER NOT NULL REFERENCES migrations(id),
    slug TEXT NOT NULL,
    scope TEXT NOT NULL CHECK (scope IN ('endpoints', 'rules')),
    mode TEXT NOT NULL CHECK (mode IN ('adopt', 'retire', 'translate')),
    stage TEXT NOT NULL CHECK (stage IN ('applied', 'reverted')),
    targets TEXT NOT NULL,
    evidence TEXT NOT NULL,
    created_ms INTEGER NOT NULL,
    applied_ms INTEGER NOT NULL,
    reverted_ms INTEGER
);
CREATE INDEX IF NOT EXISTS migration_batches_by_migration ON migration_batches(migration, id);
"""


class Storage:
    def __init__(self, path: Path, clock=None):
        self.path = path
        self.clock = clock or (lambda: time.time_ns() // 1_000_000)
        path.parent.mkdir(parents=True, exist_ok=True)
        with self.connection() as db:
            current = db.execute("PRAGMA user_version").fetchone()[0]
            if current == 0:
                script = Path(__file__).with_name("schema.sql").read_text(encoding="utf-8")
                db.executescript(f"BEGIN IMMEDIATE;\n{script}\nPRAGMA user_version = {SCHEMA_VERSION};\nCOMMIT;")
            elif current == 1:
                db.executescript(
                    "BEGIN IMMEDIATE;\n" + _MIGRATION_TABLES +
                    f"\nPRAGMA user_version = {SCHEMA_VERSION};\nCOMMIT;"
                )
            elif current != SCHEMA_VERSION:
                raise RuntimeError(f"状态库版本 {current} 不受当前服务支持")
            db.execute("PRAGMA journal_mode = WAL")

    @contextmanager
    def connection(self):
        db = sqlite3.connect(self.path, timeout=4, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys = ON")
            db.execute("PRAGMA synchronous = FULL")
            yield db
        finally:
            db.close()

    @contextmanager
    def transaction(self, *, write=False):
        with self.connection() as db:
            try:
                db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                yield db, self.clock()
                db.commit()
            except sqlite3.OperationalError as exc:
                db.rollback()
                if getattr(exc, "sqlite_errorcode", 0) & 255 in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                    raise Rejected("storage_busy", "状态库正忙，请稍后重试", 503) from exc
                raise
            except BaseException:
                db.rollback()
                raise
