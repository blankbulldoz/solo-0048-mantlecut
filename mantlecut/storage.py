import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

from .errors import Rejected

SCHEMA_VERSION = 2

# 代际 1 库到代际 2：登记端与领取件补上能力快照列。既有行按登记时协议取默认能力
# （代际 1 仅 off，代际 2 接受两种压缩且批量上限为上限值）。
MIGRATIONS = {1: (
    "ALTER TABLE subscribers ADD COLUMN capabilities TEXT NOT NULL DEFAULT '{}'",
    "ALTER TABLE subscribers ADD COLUMN capability_seq INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE offers ADD COLUMN capabilities TEXT NOT NULL DEFAULT '{}'",
    "ALTER TABLE offers ADD COLUMN capability_seq INTEGER NOT NULL DEFAULT 0",
    """UPDATE subscribers SET capabilities = CASE wire
         WHEN 1 THEN '{"compression":["off"],"max_burst":16384}'
         ELSE '{"compression":["off","gzip"],"max_burst":16384}' END""",
    """UPDATE offers SET capabilities = (SELECT s.capabilities FROM subscribers s
         WHERE s.slug = offers.slug AND s.node = offers.node),
         capability_seq = (SELECT s.capability_seq FROM subscribers s
         WHERE s.slug = offers.slug AND s.node = offers.node)""",
)}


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
            elif current in MIGRATIONS:
                steps = "".join(f"{step};\n" for step in MIGRATIONS[current])
                db.executescript(f"BEGIN IMMEDIATE;\n{steps}PRAGMA user_version = {SCHEMA_VERSION};\nCOMMIT;")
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
