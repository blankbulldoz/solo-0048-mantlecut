import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

from .errors import Rejected

SCHEMA_VERSION = 2

# 代际 2 增加预约激活列与漏窗标记。旧库中的发布与领取件均为即时语义，新列保持 NULL。
MIGRATIONS = {
    2: (
        "ALTER TABLE releases ADD COLUMN activate_at_ms INTEGER",
        "ALTER TABLE releases ADD COLUMN activated_ms INTEGER",
        "ALTER TABLE offers ADD COLUMN activate_at_ms INTEGER",
        """CREATE TABLE IF NOT EXISTS rollout_misses (
               release INTEGER NOT NULL REFERENCES releases(id),
               slug TEXT NOT NULL,
               node TEXT NOT NULL,
               at_ms INTEGER NOT NULL,
               PRIMARY KEY (release, node),
               FOREIGN KEY (slug, node) REFERENCES subscribers(slug, node)
           )""",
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
                for version in range(current + 1, SCHEMA_VERSION + 1):
                    for statement in MIGRATIONS[version]:
                        db.execute(statement)
                db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
                db.commit()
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
