import base64

from . import bases, events, revisions, targets, wire
from .errors import missing


def get_owned(db, slug, node, seq):
    row = db.execute("SELECT * FROM offers WHERE slug = ? AND node = ? AND seq = ?", (slug, node, seq)).fetchone()
    if row is None:
        raise missing("领取件")
    return row


def list_offers(db, slug, node, now):
    rows = db.execute(
        """SELECT o.seq, o.release, o.sha256, o.state, o.issued_ms, o.expires_ms, r.revision,
                  a.received_ms, a.reason
           FROM offers o JOIN releases r ON r.id = o.release LEFT JOIN receipts a ON o.seq = a.seq
           WHERE o.slug = ? AND o.node = ? ORDER BY o.seq DESC LIMIT 40""", (slug, node),
    )
    return [dict(row, state="expired" if row["state"] == "open" and row["expires_ms"] <= now else row["state"]) for row in rows]


def _envelope(row, revision, basis_row=None):
    """按端声明的底本封装领取件。

    目标与底本字节相同：identical，零增量；底本可还原目标：delta，只带差量；
    没有可用底本：full，完整制品。sha256 始终是完整目标的摘要，回执据此核对。
    """
    envelope = {
        "kind": "offer", "seq": row["seq"], "revision": revision,
        "release": row["release"], "expires_ms": row["expires_ms"], "sha256": row["sha256"], "size": len(row["payload"]),
    }
    if basis_row is None:
        envelope.update(mode="full", **wire.pack(row["payload"]))
    elif basis_row["sha256"] == row["sha256"]:
        envelope.update(mode="identical", basis_sha256=basis_row["sha256"])
    else:
        body = wire.patch(basis_row["payload"], row["payload"])
        if len(body) < len(row["payload"]):
            envelope.update(
                mode="delta", basis_sha256=basis_row["sha256"],
                patch_b64=base64.b64encode(body).decode("ascii"),
            )
        else:
            envelope.update(mode="full", **wire.pack(row["payload"]))
    return envelope


def _basis(db, slug, node, claimed):
    """端要能证明自己持有底本：摘要须是本服务确曾发给该端的某笔领取件字节。

    曾经的候选在撤回后同样可以作底本，端重借旧字节补领稳态即可少传；
    但服务端从未发给该端的摘要一概不认，只能改发完整制品。
    """
    if claimed is None:
        return None
    row = bases.find(db, slug, node, claimed)
    return row if bases.delivered(db, slug, node, claimed) else None


def pull(db, now, subscriber, ttl_ms, *, basis=None, delta=True):
    slug, node = subscriber["slug"], subscriber["node"]
    if subscriber["paused"]:
        return {"kind": "idle", "reason": "paused"}
    target = targets.for_node(db, slug, node)
    basis_row = _basis(db, slug, node, basis) if delta else None
    basis_rejected = bool(delta and basis is not None and basis_row is None)

    def envelope(row, revision):
        return dict(_envelope(row, revision, basis_row), basis_rejected=basis_rejected)

    pending = db.execute("SELECT * FROM offers WHERE slug = ? AND node = ? AND state = 'open'", (slug, node)).fetchone()
    if pending:
        if target and pending["release"] == target["id"] and pending["expires_ms"] > now:
            if basis_row is not None:
                bases.touch(db, now, slug, node, basis_row["sha256"])
            return envelope(pending, target["revision"])
        state = "expired" if pending["expires_ms"] <= now else "superseded"
        db.execute("UPDATE offers SET state = ? WHERE seq = ?", (state, pending["seq"]))
        events.record(db, slug, now, f"offer_{state}", node=node, seq=pending["seq"])
    if target is None:
        return {"kind": "idle", "reason": "no_target"}
    latest = db.execute(
        """SELECT release, seq FROM offers WHERE slug = ? AND node = ? AND state = 'applied' ORDER BY seq DESC LIMIT 1""",
        (slug, node),
    ).fetchone()
    if latest and latest["release"] == target["id"]:
        uncertain = db.execute(
            """SELECT 1 FROM offers WHERE slug = ? AND node = ? AND seq > ?
               AND release != ? AND state IN ('expired', 'superseded') LIMIT 1""",
            (slug, node, latest["seq"], target["id"]),
        ).fetchone()
        if uncertain is None:
            return {"kind": "idle", "reason": "current", "release": target["id"]}
    rejected_target = db.execute(
        "SELECT 1 FROM offers WHERE slug = ? AND node = ? AND release = ? AND state = 'rejected'",
        (slug, node, target["id"]),
    ).fetchone()
    if rejected_target:
        return {"kind": "idle", "reason": "rejected", "release": target["id"]}
    revision = revisions.get(db, slug, target["revision"])
    _, _, payload = wire.compile_for(revision["base"], revision["layers"], subscriber["tags"], subscriber["wire"])
    seq = db.execute(
        """INSERT INTO offers(slug, node, release, sha256, payload, issued_ms, expires_ms, state)
           VALUES (?, ?, ?, ?, ?, ?, ?, 'open')""",
        (slug, node, target["id"], wire.digest(payload), payload, now, now + ttl_ms),
    ).lastrowid
    events.record(db, slug, now, "offer_issued", node=node, seq=seq, release=target["id"], revision=target["revision"])
    bases.record(db, now, slug, node, target["id"], payload)
    if basis_row is not None:
        bases.touch(db, now, slug, node, basis_row["sha256"])
        events.record(db, slug, now, "offer_delta_issued", node=node, seq=seq,
                      basis=basis_row["sha256"], target=wire.digest(payload))
    elif basis is not None:
        events.record(db, slug, now, "basis_unavailable", node=node, seq=seq, basis=basis)
    return envelope(get_owned(db, slug, node, seq), revision["id"])
