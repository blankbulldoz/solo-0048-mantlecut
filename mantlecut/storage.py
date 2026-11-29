import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

from .errors import Rejected

SCHEMA_VERSION = 2

# 增量迁移：旧状态库只做加列，不重写任何已封存内容或制品摘要。
MIGRATIONS = {
    2: (
        "ALTER TABLE channels ADD COLUMN parent_slug TEXT REFERENCES channels(slug)",
        "ALTER TABLE channels ADD COLUMN overrides TEXT NOT NULL DEFAULT '[]'",
        "ALTER TABLE revisions ADD COLUMN upstream_revision INTEGER REFERENCES revisions(id)",
    ),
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
                        for statement in MIGRATIONS[version]:
                            db.execute(statement)
                    db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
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
            except BaseException:
                db.rollback()
                raise
