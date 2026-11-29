import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

from .errors import Rejected

SCHEMA_VERSION = 2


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
                # v2 只新增区域批准表，既有配置线、版本、发布和回执原样保留。
                script = (
                    "CREATE TABLE IF NOT EXISTS approvals (\n"
                    "    id INTEGER PRIMARY KEY,\n"
                    "    slug TEXT NOT NULL REFERENCES channels(slug),\n"
                    "    revision INTEGER NOT NULL REFERENCES revisions(id),\n"
                    "    scope_key TEXT NOT NULL CHECK (scope_key IN ('site', 'node')),\n"
                    "    scope_value TEXT NOT NULL,\n"
                    "    digest TEXT NOT NULL,\n"
                    "    approver TEXT NOT NULL,\n"
                    "    batch INTEGER NOT NULL,\n"
                    "    at_ms INTEGER NOT NULL,\n"
                    "    UNIQUE (slug, revision, scope_key, scope_value, batch)\n"
                    ");\n"
                    "CREATE INDEX IF NOT EXISTS approvals_by_scope ON approvals(slug, scope_key, scope_value, id DESC);\n"
                )
                db.executescript(f"BEGIN IMMEDIATE;\n{script}\nPRAGMA user_version = {SCHEMA_VERSION};\nCOMMIT;")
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
