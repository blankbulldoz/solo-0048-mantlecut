import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

from .errors import CommittedConflict, Rejected

SCHEMA_VERSION = 2

MIGRATIONS = {
    2: """
CREATE TABLE IF NOT EXISTS revision_snapshots (
    slug TEXT NOT NULL,
    revision INTEGER NOT NULL,
    generation INTEGER NOT NULL,
    title TEXT NOT NULL,
    base TEXT NOT NULL,
    layers TEXT NOT NULL,
    PRIMARY KEY (slug, revision, generation)
);
CREATE TABLE IF NOT EXISTS pending_edits (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    slug TEXT NOT NULL,
    revision INTEGER NOT NULL,
    base_generation INTEGER NOT NULL,
    title TEXT NOT NULL,
    base TEXT NOT NULL,
    layers TEXT NOT NULL,
    conflicts TEXT NOT NULL,
    merged_base TEXT,
    merged_layers TEXT,
    created_ms INTEGER NOT NULL,
    applied_ms INTEGER,
    discarded_ms INTEGER
);
CREATE INDEX IF NOT EXISTS pending_by_revision ON pending_edits(slug, revision, id);
INSERT OR IGNORE INTO revision_snapshots(slug, revision, generation, title, base, layers)
SELECT slug, id, generation, title, base, layers FROM revisions;
""",
}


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
            elif current < SCHEMA_VERSION:
                db.execute("BEGIN IMMEDIATE")
                try:
                    for version in range(current + 1, SCHEMA_VERSION + 1):
                        for statement in MIGRATIONS[version].split(";"):
                            if statement.strip():
                                db.execute(statement)
                        db.execute(f"PRAGMA user_version = {version}")
                    db.commit()
                except BaseException:
                    db.rollback()
                    raise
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
            except CommittedConflict:
                db.commit()
                raise
            except BaseException:
                db.rollback()
                raise
