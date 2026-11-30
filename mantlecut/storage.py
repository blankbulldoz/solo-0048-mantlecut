import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

from .errors import Rejected

SCHEMA_VERSION = 2

# 新版本表追加在完整建表脚本之后；旧库按用户版本逐段补建。
MIGRATIONS = {
    2: """
CREATE TABLE IF NOT EXISTS triage_cases (
    id INTEGER PRIMARY KEY,
    slug TEXT NOT NULL REFERENCES channels(slug),
    node TEXT NOT NULL,
    stage TEXT NOT NULL CHECK (stage IN ('open', 'closed')),
    opened_ms INTEGER NOT NULL,
    closed_ms INTEGER,
    CHECK ((stage = 'closed') = (closed_ms IS NOT NULL)),
    FOREIGN KEY (slug, node) REFERENCES subscribers(slug, node)
);
CREATE UNIQUE INDEX IF NOT EXISTS one_open_case ON triage_cases(slug, node) WHERE stage = 'open';
CREATE INDEX IF NOT EXISTS triage_cases_by_channel ON triage_cases(slug, stage, id DESC);
CREATE TABLE IF NOT EXISTS triage_assignments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    case_id INTEGER NOT NULL REFERENCES triage_cases(id),
    seq INTEGER NOT NULL,
    actor TEXT NOT NULL,
    assignee TEXT NOT NULL CHECK (assignee IN ('site', 'config')),
    evidence TEXT NOT NULL,
    at_ms INTEGER NOT NULL,
    UNIQUE (case_id, seq)
);
CREATE INDEX IF NOT EXISTS triage_assignments_by_case ON triage_assignments(case_id, seq);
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
            elif current > SCHEMA_VERSION:
                raise RuntimeError(f"状态库版本 {current} 不受当前服务支持")
            else:
                for version in range(current + 1, SCHEMA_VERSION + 1):
                    db.executescript(f"BEGIN IMMEDIATE;\n{MIGRATIONS[version]}\nPRAGMA user_version = {version};\nCOMMIT;")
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
