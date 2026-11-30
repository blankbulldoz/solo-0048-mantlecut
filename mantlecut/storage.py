import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

from .errors import Rejected

SCHEMA_VERSION = 2
LEGACY_VERSION = 1

# V1 -> V2 rebuild order. Referenced tables come first so that every table can
# be copied before its dependants; indices are recreated from schema.sql.
TABLE_ORDER = ("channels", "revisions", "subscribers", "releases", "seats", "offers", "receipts", "events")


def _schema_script():
    return Path(__file__).with_name("schema.sql").read_text(encoding="utf-8")


def _schema_statements():
    """Schema statements one by one, so a rebuild never leaves a savepoint."""
    return [chunk.strip() + ";" for chunk in _schema_script().split(";") if chunk.strip()]


def _table_names(db):
    return [row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type = 'table' AND name NOT LIKE 'sqlite_%'")]


def _copy_row_statement(db, table):
    """Copy every legacy row by column name, leaving columns absent in v1 at their default."""
    columns = [row[1] for row in db.execute(f'PRAGMA table_info("{table}__legacy")')]
    target = [row[1] for row in db.execute(f'PRAGMA table_info("{table}")')]
    unknown = set(columns) - set(target)
    if unknown:
        raise RuntimeError(f"迁移时发现未知字段：{table}.{sorted(unknown)[0]}")
    selected = ", ".join(f'"{name}"' for name in columns)
    return f'INSERT INTO "{table}" ({selected}) SELECT {selected} FROM "{table}__legacy"'


def _explicit_indexes(db):
    return [row[0] for row in db.execute(
        "SELECT name FROM sqlite_schema WHERE type = 'index' AND name NOT LIKE 'sqlite_%'"
    )]


def migrate_v1(db):
    """Rebuild a v1 database into the STRICT v2 layout inside one transaction.

    The documented SQLite table-rebuild procedure: foreign keys are off while
    tables are renamed, recreated and copied, then ``PRAGMA foreign_key_check``
    proves the rebuilt graph before the caller commits. Any failure rolls the
    whole transaction back, so the file stays byte-for-byte v1.

    ``ALTER TABLE ... RENAME`` retargets the old indices at the legacy tables but
    keeps their names, so they are dropped first and recreated by schema.sql;
    otherwise ``CREATE INDEX IF NOT EXISTS`` would skip them and dropping the
    legacy tables would take them away.
    """
    existing = _table_names(db)
    if not existing:
        return False
    expected = set(TABLE_ORDER)
    if set(existing) != expected:
        raise RuntimeError("状态库表布局与版本 1 不符：发现 " + "、".join(sorted(set(existing) - expected) or sorted(expected - set(existing))))
    if db.execute("SELECT count(*) FROM sqlite_schema WHERE type = 'trigger'").fetchone()[0]:
        raise RuntimeError("版本 1 状态库存在迁移未覆盖的触发器")
    if db.execute("PRAGMA foreign_keys").fetchone()[0]:
        raise RuntimeError("迁移前须关闭外键强制，由迁移结束后的 foreign_key_check 校验")
    indices = _explicit_indexes(db)
    for table in TABLE_ORDER:
        db.execute(f'ALTER TABLE "{table}" RENAME TO "{table}__legacy"')
    for name in indices:
        db.execute(f'DROP INDEX "{name}"')
    for statement in _schema_statements():
        db.execute(statement)
    for table in TABLE_ORDER:
        db.execute(_copy_row_statement(db, table))
    for table in TABLE_ORDER:
        db.execute(f'DROP TABLE "{table}__legacy"')
    problems = db.execute("PRAGMA foreign_key_check").fetchall()
    if problems:
        raise RuntimeError(f"迁移后外键校验失败：{problems[0]}")
    missing = set(indices) - set(_explicit_indexes(db))
    if missing:
        raise RuntimeError("迁移后缺少索引：" + "、".join(sorted(missing)))
    db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
    return True


class Storage:
    def __init__(self, path: Path, clock=None):
        self.path = path
        self.clock = clock or (lambda: time.time_ns() // 1_000_000)
        path.parent.mkdir(parents=True, exist_ok=True)
        with self.connection() as db:
            current = db.execute("PRAGMA user_version").fetchone()[0]
            if current == 0:
                script = _schema_script()
                db.executescript(f"BEGIN IMMEDIATE;\n{script}\nPRAGMA user_version = {SCHEMA_VERSION};\nCOMMIT;")
            elif current == LEGACY_VERSION:
                db.execute("PRAGMA foreign_keys = OFF")
                db.execute("BEGIN IMMEDIATE;")
                try:
                    migrate_v1(db)
                    db.execute("COMMIT")
                except BaseException:
                    db.execute("ROLLBACK")
                    raise
                finally:
                    db.execute("PRAGMA foreign_keys = ON")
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
