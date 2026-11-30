import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

from .errors import Rejected

SCHEMA_VERSION = 2

# 旧状态库的增量迁移：仅调整结构，不改变任何冻结席位的业务含义。
MIGRATIONS = {
    1: [
        "ALTER TABLE seats RENAME TO seats_legacy",
        """CREATE TABLE seats (
            release INTEGER NOT NULL REFERENCES releases(id),
            slug TEXT NOT NULL,
            node TEXT NOT NULL,
            rank INTEGER NOT NULL,
            trial INTEGER NOT NULL CHECK (trial IN (0, 1)),
            step INTEGER,
            site TEXT,
            PRIMARY KEY (release, node),
            UNIQUE (release, rank),
            FOREIGN KEY (slug, node) REFERENCES subscribers(slug, node)
        )""",
        # 旧库只有“试发/一次全量”两步：试发席位留在第 0 步，
        # 已处于 wide 的发布其非试发席位归入第 1 步。
        """INSERT INTO seats(release, slug, node, rank, trial, step, site)
           SELECT s.release, s.slug, s.node, s.rank, s.trial,
                  CASE WHEN s.trial = 1 THEN 0
                       WHEN r.stage = 'trial' THEN NULL
                       ELSE 1 END,
                  json_extract(u.tags, '$.site')
           FROM seats_legacy s
           JOIN releases r ON r.id = s.release
           JOIN subscribers u ON u.slug = s.slug AND u.node = s.node""",
        "DROP TABLE seats_legacy",
        """CREATE TABLE IF NOT EXISTS widen_steps (
            id INTEGER PRIMARY KEY,
            release INTEGER NOT NULL REFERENCES releases(id),
            step INTEGER NOT NULL,
            site TEXT,
            created_ms INTEGER NOT NULL,
            UNIQUE (release, step)
        )""",
        # 已全量过的旧发布补记一条第 1 步，证据仍来自原 seats/offers。
        """INSERT INTO widen_steps(release, step, site, created_ms)
           SELECT id, 1, NULL, COALESCE(widened_ms, started_ms) FROM releases
           WHERE stage IN ('wide', 'stable', 'withdrawn') AND widened_ms IS NOT NULL""",
    ],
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
                    for version in range(current, SCHEMA_VERSION):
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
