"""证据三态与本地快照缓存。

- ``fresh``：本轮审阅成功取到实例的在线应答，应答同时已写入本地快照。
- ``stale``：实例此刻不可达，使用该对象上一次成功取到的旧快照。
- ``unverified``：实例可达但没有该对象，或实例不可达且本地从无快照。

缓存是审阅台自己的本地状态，与被审实例的 SQLite 完全独立；任何时候
缓存都不会让一条记录伪装成新鲜证据。
"""

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path

FRESH = "fresh"
STALE = "stale"
UNVERIFIED = "unverified"

LABELS = {FRESH: "新鲜证据", STALE: "旧快照", UNVERIFIED: "没有证据"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS snapshot_cache (
    instance  TEXT NOT NULL,
    kind      TEXT NOT NULL,
    slug      TEXT NOT NULL,
    object_id TEXT NOT NULL,
    payload   TEXT NOT NULL,
    fetched_ms INTEGER NOT NULL,
    PRIMARY KEY (instance, kind, slug, object_id)
);
"""


class EvidenceCache:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connection() as db:
            db.execute("PRAGMA journal_mode = WAL")
            db.executescript(SCHEMA)

    @contextmanager
    def connection(self):
        db = sqlite3.connect(self.path, timeout=4, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA busy_timeout = 4000")
            yield db
        finally:
            db.close()

    def store(self, instance, kind, object_id, payload, now_ms):
        with self.connection() as db:
            db.execute(
                """INSERT INTO snapshot_cache(instance, kind, slug, object_id, payload, fetched_ms)
                   VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT(instance, kind, slug, object_id)
                   DO UPDATE SET payload = excluded.payload, fetched_ms = excluded.fetched_ms""",
                (instance.name, kind, instance.slug, str(object_id),
                 json.dumps(payload, ensure_ascii=False, allow_nan=False), now_ms),
            )

    def load(self, instance, kind, object_id):
        with self.connection() as db:
            row = db.execute(
                "SELECT payload, fetched_ms FROM snapshot_cache WHERE instance = ? AND kind = ? AND slug = ? AND object_id = ?",
                (instance.name, kind, instance.slug, str(object_id)),
            ).fetchone()
        if row is None:
            return None
        return {"payload": json.loads(row["payload"]), "fetched_ms": row["fetched_ms"]}

    def list_for(self, instance, kind):
        with self.connection() as db:
            rows = db.execute(
                "SELECT object_id, payload, fetched_ms FROM snapshot_cache WHERE instance = ? AND kind = ? AND slug = ?",
                (instance.name, kind, instance.slug),
            ).fetchall()
        return [{"object_id": row["object_id"], "payload": json.loads(row["payload"]),
                 "fetched_ms": row["fetched_ms"]} for row in rows]


def classify(fetch_error, snapshot):
    """根据在线取数结果和本地快照给出三态。"""
    if fetch_error is None:
        return FRESH
    if snapshot is not None:
        return STALE
    return UNVERIFIED


def status_body(state, *, detail=None, fetched_ms=None):
    body = {"state": state, "label": LABELS[state]}
    if detail is not None:
        body["detail"] = detail
    if fetched_ms is not None:
        body["fetched_ms"] = fetched_ms
    return body
