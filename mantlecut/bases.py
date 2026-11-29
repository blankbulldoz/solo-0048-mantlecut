from . import events, wire
from .errors import Rejected

HEX = set("0123456789abcdef")


def _fingerprint(value):
    if not isinstance(value, str) or len(value) != 64 or not set(value) <= HEX:
        raise Rejected("invalid_basis", "底本摘要应为 64 位小写十六进制")
    return value


def record(db, now, slug, node, release, payload):
    """登记实际下发给该端的完整制品字节，作为将来差量的底本账。

    每笔领取都按目标完整字节登记；同一端同一摘要只留一份，重发不重复入账。
    底本账只说明服务端确曾发出这些字节，是否真的落在端上由端自证：端须在
    本地核验还原后字节的摘要，失配即丢弃并重取完整制品。每端只保留最近
    若干份底本，更早的底本被清理后，端会收到完整制品，不影响签收。
    """
    fingerprint = wire.digest(payload)
    inserted = db.execute(
        """INSERT OR IGNORE INTO bases(slug, node, sha256, release, payload, recorded_ms, last_sent_ms)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (slug, node, fingerprint, release, payload, now, now),
    ).rowcount
    if inserted:
        db.execute(
            """DELETE FROM bases WHERE slug = ? AND node = ? AND rowid NOT IN (
                 SELECT rowid FROM bases WHERE slug = ? AND node = ? ORDER BY recorded_ms DESC LIMIT 8)""",
            (slug, node, slug, node),
        )
        events.record(db, slug, now, "basis_recorded", node=node, sha256=fingerprint, release=release)
    return fingerprint


def find(db, slug, node, fingerprint):
    """返回服务端确曾发给该端的底本；未下发或内容不符的摘要概不认账。"""
    fingerprint = _fingerprint(fingerprint)
    row = db.execute(
        "SELECT * FROM bases WHERE slug = ? AND node = ? AND sha256 = ?", (slug, node, fingerprint),
    ).fetchone()
    if row is None or wire.digest(row["payload"]) != fingerprint:
        return None
    return row


def delivered(db, slug, node, fingerprint):
    """底本摘要还须对应该端一笔真实领取件，防止从未下发过的字节被当作底本。"""
    row = db.execute(
        "SELECT 1 FROM offers WHERE slug = ? AND node = ? AND sha256 = ? LIMIT 1", (slug, node, fingerprint),
    ).fetchone()
    return row is not None


def touch(db, now, slug, node, fingerprint):
    """记录底本最近一次被用于封装领取件的时刻，供运维核对。"""
    db.execute(
        "UPDATE bases SET last_sent_ms = ? WHERE slug = ? AND node = ? AND sha256 = ?",
        (now, slug, node, fingerprint),
    )


def stock(db, slug, node):
    """供代理核对：服务端记录中本端曾收到过的底本摘要。"""
    rows = db.execute(
        "SELECT sha256, release, recorded_ms, last_sent_ms FROM bases WHERE slug = ? AND node = ? ORDER BY recorded_ms DESC",
        (slug, node),
    )
    return [dict(row) for row in rows]
