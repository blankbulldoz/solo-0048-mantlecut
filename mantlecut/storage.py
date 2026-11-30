import json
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
                db.execute("BEGIN IMMEDIATE")
                _statements(db, script)
                db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
                db.commit()
            elif current == 1:
                _upgrade_to_v2(db)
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


def _statements(db, script):
    for statement in script.split(";"):
        if statement.strip():
            db.execute(statement)


def _legacy_ok(payload):
    """判断一份已发放制品是否仍可由代际 1 表达。"""
    try:
        value = json.loads(payload.decode("utf-8"))
        if not isinstance(value, dict):
            return False
        if value.get("compression", "off") != "off":
            return False
        return value.get("poll_ms", 0) % 1000 == 0 and value.get("flush_ms", 0) % 1000 == 0
    except (ValueError, UnicodeError, TypeError):
        return False


def _upgrade_to_v2(db):
    """为既有领取件补记发放时的协议代际和代际 1 可表达性，并建迁移表。"""
    db.execute("BEGIN IMMEDIATE")
    try:
        db.execute("ALTER TABLE offers ADD COLUMN wire INTEGER NOT NULL DEFAULT 1")
        db.execute("ALTER TABLE offers ADD COLUMN legacy_ok INTEGER NOT NULL DEFAULT 1")
        db.execute(
            """UPDATE offers SET wire = COALESCE(
                 (SELECT s.wire FROM subscribers s WHERE s.slug = offers.slug AND s.node = offers.node), 1)"""
        )
        for row in db.execute("SELECT seq, wire, payload FROM offers").fetchall():
            legacy = 1 if row["wire"] == 1 or _legacy_ok(row["payload"]) else 0
            db.execute("UPDATE offers SET legacy_ok = ? WHERE seq = ?", (legacy, row["seq"]))
        script = Path(__file__).with_name("schema.sql").read_text(encoding="utf-8")
        _statements(db, script)
        db.execute("PRAGMA user_version = 2")
        db.commit()
    except BaseException:
        db.rollback()
        raise
