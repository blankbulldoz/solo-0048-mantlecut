from . import events, revisions, targets, wire
from .errors import conflict, missing
from .inputs import integer


def get_owned(db, slug, node, seq):
    row = db.execute("SELECT * FROM offers WHERE slug = ? AND node = ? AND seq = ?", (slug, node, seq)).fetchone()
    if row is None:
        raise missing("领取件")
    return row


def list_offers(db, slug, node, now):
    rows = db.execute(
        """SELECT o.seq, o.release, o.sha256, o.state, o.issued_ms, o.expires_ms, o.hard_deadline_ms,
                  o.renewals, r.revision, a.received_ms, a.reason
           FROM offers o JOIN releases r ON r.id = o.release LEFT JOIN receipts a ON o.seq = a.seq
           WHERE o.slug = ? AND o.node = ? ORDER BY o.seq DESC LIMIT 40""", (slug, node),
    )
    return [dict(row, state="expired" if row["state"] == "open" and row["expires_ms"] <= now else row["state"]) for row in rows]


def _envelope(row, revision):
    return {
        "kind": "offer", "seq": row["seq"], "revision": revision,
        "release": row["release"], "expires_ms": row["expires_ms"],
        "hard_deadline_ms": row["hard_deadline_ms"], "renewals": row["renewals"],
        **wire.pack(row["payload"]),
    }


def pull(db, now, subscriber, ttl_ms):
    slug, node = subscriber["slug"], subscriber["node"]
    if subscriber["paused"]:
        return {"kind": "idle", "reason": "paused"}
    target = targets.for_node(db, slug, node)
    pending = db.execute("SELECT * FROM offers WHERE slug = ? AND node = ? AND state = 'open'", (slug, node)).fetchone()
    if pending:
        if target and pending["release"] == target["id"] and pending["expires_ms"] > now:
            return _envelope(pending, target["revision"])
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
    rejected = db.execute(
        "SELECT 1 FROM offers WHERE slug = ? AND node = ? AND release = ? AND state = 'rejected'",
        (slug, node, target["id"]),
    ).fetchone()
    if rejected:
        return {"kind": "idle", "reason": "rejected", "release": target["id"]}
    revision = revisions.get(db, slug, target["revision"])
    _, _, payload = wire.compile_for(revision["base"], revision["layers"], subscriber["tags"], subscriber["wire"])
    hard_deadline = now + ttl_ms
    seq = db.execute(
        """INSERT INTO offers(slug, node, release, sha256, payload, issued_ms, expires_ms, hard_deadline_ms, state)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'open')""",
        (slug, node, target["id"], wire.digest(payload), payload, now, hard_deadline, hard_deadline),
    ).lastrowid
    events.record(db, slug, now, "offer_issued", node=node, seq=seq, release=target["id"], revision=target["revision"])
    return _envelope(get_owned(db, slug, node, seq), revision["id"])


def renew(db, now, subscriber, ttl_ms, seq):
    """对同一件开放领取件续期一次；硬截止始终从首次发件起算。"""
    slug, node = subscriber["slug"], subscriber["node"]
    seq = integer(seq, 1, 2**63 - 1, "领取序号")
    offer = get_owned(db, slug, node, seq)
    if subscriber["paused"]:
        raise conflict("paused_subscriber", "订阅端处于暂停状态")
    if offer["state"] != "open":
        raise conflict("offer_not_open", "领取件已结束，无法续期，请重新领取")
    if offer["expires_ms"] <= now:
        raise conflict("offer_expired", "领取件已过期，无法续期，请重新领取")
    desired = targets.for_node(db, slug, node)
    if desired is None or desired["id"] != offer["release"]:
        raise conflict("superseded_offer", "领取件的发布目标已改变，无法续期")
    if offer["renewals"] >= 1:
        # 续期应答丢失后的重送：不第二次延期，幂等返回已持久化的续期结果。
        return dict(_envelope(offer, desired["revision"]), replayed=True)
    new_expiry = min(now + ttl_ms, offer["hard_deadline_ms"])
    db.execute("UPDATE offers SET expires_ms = ?, renewals = 1 WHERE seq = ?", (new_expiry, seq))
    events.record(
        db, slug, now, "offer_renewed", node=node, seq=seq, release=offer["release"],
        expires_ms=new_expiry, hard_deadline_ms=offer["hard_deadline_ms"],
    )
    return dict(_envelope(get_owned(db, slug, node, seq), desired["revision"]), replayed=False)
