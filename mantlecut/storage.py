import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

from .errors import Rejected

SCHEMA_VERSION = 2

AREA_DDL = """
CREATE TABLE IF NOT EXISTS area_custody (
    id INTEGER PRIMARY KEY,
    slug TEXT NOT NULL REFERENCES channels(slug),
    area TEXT NOT NULL,
    custodian TEXT NOT NULL,
    started_ms INTEGER NOT NULL,
    ended_ms INTEGER
);
CREATE UNIQUE INDEX IF NOT EXISTS one_area_custodian ON area_custody(slug, area)
    WHERE ended_ms IS NULL;
CREATE INDEX IF NOT EXISTS custody_by_area ON area_custody(slug, area, id DESC);
CREATE TABLE IF NOT EXISTS clearance_decisions (
    id INTEGER PRIMARY KEY,
    release INTEGER NOT NULL REFERENCES releases(id),
    area TEXT NOT NULL,
    custodian TEXT NOT NULL,
    decision TEXT NOT NULL CHECK (decision IN ('cleared', 'held')),
    note TEXT,
    decided_ms INTEGER NOT NULL,
    custody INTEGER REFERENCES area_custody(id)
);
CREATE INDEX IF NOT EXISTS decisions_by_area ON clearance_decisions(release, area, id DESC);
CREATE TABLE IF NOT EXISTS advance_evidence (
    id INTEGER PRIMARY KEY,
    release INTEGER NOT NULL REFERENCES releases(id),
    from_stage TEXT NOT NULL,
    to_stage TEXT NOT NULL,
    decided_ms INTEGER NOT NULL,
    areas TEXT NOT NULL,
    seats TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS evidence_by_release ON advance_evidence(release, id);
"""


def _columns(db, table):
    return {row["name"] for row in db.execute(f"PRAGMA table_info({table})")}


def _migrate_1_to_2(db):
    """旧库补上区域归属与放行权：存量订阅端和席位归入 default 区域。"""
    statements = []
    if "area" not in _columns(db, "subscribers"):
        statements.append("ALTER TABLE subscribers ADD COLUMN area TEXT NOT NULL DEFAULT 'default'")
    if "area" not in _columns(db, "seats"):
        statements.append("ALTER TABLE seats ADD COLUMN area TEXT NOT NULL DEFAULT 'default'")
    statements.append(AREA_DDL)
    db.executescript("BEGIN IMMEDIATE;\n" + ";\n".join(statements) + ";\nPRAGMA user_version = 2;\nCOMMIT;")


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
                _migrate_1_to_2(db)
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
