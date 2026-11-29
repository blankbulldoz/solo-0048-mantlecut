"""备站紧急恢复服务。

备站不参与发布链：它只加载主站事先保留的稳态制品包，向失去本地配置且连不上主站
的端重发落后一版的稳态制品，并记录端回传的应用事实。所有控制面写入在此被拒绝。
"""

import hmac
import sqlite3
from contextlib import contextmanager
from pathlib import Path

from . import retention, wire
from .documents import canonical
from .errors import Rejected, conflict, missing

STANDBY_SCHEMA = """
CREATE TABLE IF NOT EXISTS standby_meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS standby_offers(
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    slug TEXT NOT NULL,
    node TEXT NOT NULL,
    release INTEGER NOT NULL,
    revision INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    payload BLOB NOT NULL,
    issued_ms INTEGER NOT NULL,
    expires_ms INTEGER NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('open', 'superseded', 'applied', 'rejected'))
);
CREATE UNIQUE INDEX IF NOT EXISTS one_open_standby_offer ON standby_offers(node) WHERE state = 'open';
CREATE TABLE IF NOT EXISTS standby_receipts(
    seq INTEGER PRIMARY KEY,
    sha256 TEXT NOT NULL,
    result TEXT NOT NULL CHECK (result IN ('applied', 'rejected')),
    reason TEXT,
    received_ms INTEGER NOT NULL
);
"""


class StandbyStore:
    def __init__(self, path: Path, bundle: dict, clock=None):
        import time
        self.path = path
        self.clock = clock or (lambda: time.time_ns() // 1_000_000)
        path.parent.mkdir(parents=True, exist_ok=True)
        with self.connection() as db:
            db.executescript(STANDBY_SCHEMA)
            identity = canonical({
                "bundle_sha256": bundle["bundle_sha256"], "slug": bundle["slug"],
                "stable_release": bundle["stable_release"], "revision": bundle["revision"],
            })
            db.execute(
                "INSERT OR IGNORE INTO standby_meta(key, value) VALUES ('bundle', ?)",
                (identity,),
            )
            stored = db.execute("SELECT value FROM standby_meta WHERE key = 'bundle'").fetchone()[0]
            if stored != identity:
                raise RuntimeError("备站状态与保留包不一致，拒绝混用不同保留包")
        self.bundle = bundle

    @contextmanager
    def connection(self):
        db = sqlite3.connect(self.path, timeout=4, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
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
            except BaseException:
                db.rollback()
                raise

    def authenticate(self, db, slug, node, key):
        try:
            entry = retention.require_node(self.bundle, slug, node)
        except Rejected as exc:
            if exc.status != 404:
                raise
            entry = None
        expected = entry["key_sha256"] if entry else "0" * 64
        known = hmac.compare_digest(wire.digest(key.encode("utf-8")), expected)
        if not key or entry is None or not known:
            raise Rejected("invalid_key", "备站凭据无效", 401)
        return entry


def _envelope(row, bundle):
    return {
        "kind": "offer", "mode": "standby", "seq": row["seq"], "revision": row["revision"],
        "release": row["release"], "expires_ms": row["expires_ms"], "bundle_id": bundle["bundle_sha256"],
        **wire.pack(row["payload"]),
    }


def pull(store: StandbyStore, slug, node, key, ttl_ms):
    with store.transaction(write=True) as (db, now):
        entry = store.authenticate(db, slug, node, key)
        pending = db.execute("SELECT * FROM standby_offers WHERE node = ? AND state = 'open'", (node,)).fetchone()
        if pending:
            if pending["expires_ms"] > now:
                return _envelope(pending, store.bundle)
            db.execute("UPDATE standby_offers SET state = 'superseded' WHERE seq = ?", (pending["seq"],))
        seq = db.execute(
            """INSERT INTO standby_offers(slug, node, release, revision, sha256, payload, issued_ms, expires_ms, state)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'open')""",
            (slug, node, store.bundle["stable_release"], store.bundle["revision"],
             entry["sha256"], entry["payload"], now, now + ttl_ms),
        ).lastrowid
        return _envelope(db.execute("SELECT * FROM standby_offers WHERE seq = ?", (seq,)).fetchone(), store.bundle)


def accept_receipt(store: StandbyStore, slug, node, key, seq, fingerprint, result, reason):
    import re
    hex64 = re.compile(r"[0-9a-f]{64}\Z")
    if not isinstance(seq, int) or not 1 <= seq <= 2**63 - 1:
        raise Rejected("invalid_seq", "领取序号须为正整数")
    if not isinstance(fingerprint, str) or not hex64.fullmatch(fingerprint):
        raise Rejected("invalid_digest", "sha256 应为 64 位小写十六进制摘要")
    if result == "rejected":
        if not isinstance(reason, str) or not reason or len(reason) > 280:
            raise Rejected("invalid_receipt", "拒绝需要不超过 280 字的原因")
    elif result != "applied" or reason is not None:
        raise Rejected("invalid_receipt", "回执状态使用 applied 或 rejected，只有拒绝需要原因")
    with store.transaction(write=True) as (db, now):
        store.authenticate(db, slug, node, key)
        offer = db.execute("SELECT * FROM standby_offers WHERE node = ? AND seq = ?", (node, seq)).fetchone()
        if offer is None:
            raise missing("备站领取件")
        if not hmac.compare_digest(offer["sha256"], fingerprint):
            raise conflict("digest_mismatch", "回执摘要与领取字节不一致")
        existing = db.execute("SELECT * FROM standby_receipts WHERE seq = ?", (seq,)).fetchone()
        if existing:
            if (existing["result"], existing["reason"]) != (result, reason):
                raise conflict("receipt_conflict", "领取件已有不同终态回执")
            return dict(existing, replayed=True, bundle_id=store.bundle["bundle_sha256"], node=node)
        if offer["state"] != "open" or offer["expires_ms"] <= now:
            raise conflict("offer_expired", "领取件已过期或已终结，请重新领取")
        db.execute(
            "INSERT INTO standby_receipts(seq, sha256, result, reason, received_ms) VALUES (?, ?, ?, ?, ?)",
            (seq, fingerprint, result, reason, now),
        )
        db.execute("UPDATE standby_offers SET state = ? WHERE seq = ?", (result, seq))
        return {
            "seq": seq, "sha256": fingerprint, "result": result, "reason": reason,
            "received_ms": now, "replayed": False, "bundle_id": store.bundle["bundle_sha256"], "node": node,
        }


def build_report(store: StandbyStore):
    with store.transaction() as (db, _):
        rows = db.execute(
            """SELECT o.slug, o.node, o.release, o.revision, o.seq, o.sha256,
                      r.result, r.reason, r.received_ms
               FROM standby_offers o JOIN standby_receipts r ON r.seq = o.seq
               ORDER BY o.seq""",
        ).fetchall()
    return {
        "kind": "mantlecut-standby-report",
        "bundle_id": store.bundle["bundle_sha256"],
        "slug": store.bundle["slug"],
        "stable_release": store.bundle["stable_release"],
        "revision": store.bundle["revision"],
        "receipts": [dict(row) for row in rows],
    }
