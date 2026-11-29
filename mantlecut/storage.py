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
            elif current != SCHEMA_VERSION:
                self._upgrade(db, current)
            db.execute("PRAGMA journal_mode = WAL")

    def _upgrade(self, db, current):
        if current != 1:
            raise RuntimeError(f"状态库版本 {current} 不受当前服务支持")
        columns = {row["name"] for row in db.execute("PRAGMA table_info(offers)")}
        statements = []
        if "candidate" not in columns:
            statements.append("ALTER TABLE offers ADD COLUMN candidate INTEGER NOT NULL DEFAULT 1 CHECK (candidate IN (0, 1))")
        statements.extend([
            "CREATE TABLE IF NOT EXISTS site_policies ("
            " slug TEXT NOT NULL REFERENCES channels(slug), site TEXT NOT NULL,"
            " threshold INTEGER NOT NULL CHECK (threshold BETWEEN 1 AND 1000),"
            " disposition TEXT NOT NULL CHECK (disposition IN ('expire', 'revoke')),"
            " enabled_ms INTEGER NOT NULL, PRIMARY KEY (slug, site))",
            "CREATE TABLE IF NOT EXISTS site_blocks ("
            " id INTEGER PRIMARY KEY, slug TEXT NOT NULL REFERENCES channels(slug), site TEXT NOT NULL,"
            " threshold INTEGER NOT NULL CHECK (threshold BETWEEN 1 AND 1000),"
            " disposition TEXT NOT NULL CHECK (disposition IN ('expire', 'revoke')),"
            " triggered_ms INTEGER NOT NULL, released_ms INTEGER, evidence TEXT NOT NULL,"
            " CHECK (released_ms IS NULL OR released_ms >= triggered_ms))",
            "CREATE UNIQUE INDEX IF NOT EXISTS one_live_site_block ON site_blocks(slug, site) WHERE released_ms IS NULL",
            "CREATE INDEX IF NOT EXISTS site_blocks_by_channel ON site_blocks(slug, id DESC)",
            "CREATE TABLE IF NOT EXISTS site_block_offers ("
            " block INTEGER NOT NULL REFERENCES site_blocks(id), seq INTEGER NOT NULL REFERENCES offers(seq),"
            " disposition TEXT NOT NULL CHECK (disposition IN ('revoked', 'in_flight')), PRIMARY KEY (block, seq))",
        ])
        script = "BEGIN IMMEDIATE;\n" + ";\n".join(statements) + f";\nPRAGMA user_version = {SCHEMA_VERSION};\nCOMMIT;"
        db.executescript(script)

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
