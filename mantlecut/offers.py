from . import events, overrides, revisions, targets, wire
from .errors import conflict, missing, Rejected


def get_owned(db, slug, node, seq):
    row = db.execute("SELECT * FROM offers WHERE slug = ? AND node = ? AND seq = ?", (slug, node, seq)).fetchone()
    if row is None:
        raise missing("领取件")
    return row


def list_offers(db, slug, node, now):
    rows = db.execute(
        """SELECT o.seq, o.release, o.override, o.sha256, o.state, o.issued_ms, o.expires_ms, r.revision,
                  a.received_ms, a.reason
           FROM offers o JOIN releases r ON r.id = o.release LEFT JOIN receipts a ON o.seq = a.seq
           WHERE o.slug = ? AND o.node = ? ORDER BY o.seq DESC LIMIT 40""", (slug, node),
    )
    return [dict(row, state="expired" if row["state"] == "open" and row["expires_ms"] <= now else row["state"]) for row in rows]


def _envelope(row, revision):
    envelope = {
        "kind": "offer", "seq": row["seq"], "revision": revision,
        "release": row["release"], "expires_ms": row["expires_ms"], **wire.pack(row["payload"]),
    }
    if row["override"] is not None:
        envelope["override"] = row["override"]
    return envelope


def pull(db, now, subscriber, ttl_ms):
    slug, node = subscriber["slug"], subscriber["node"]
    if subscriber["paused"]:
        return {"kind": "idle", "reason": "paused"}
    target = targets.for_node(db, slug, node)
    override = overrides.active_for(db, slug, node, now) if target else None
    desired = override["id"] if override else None
    pending = db.execute("SELECT * FROM offers WHERE slug = ? AND node = ? AND state = 'open'", (slug, node)).fetchone()
    if pending:
        matches = target and pending["release"] == target["id"] and pending["override"] == desired
        if matches and pending["expires_ms"] > now:
            return _envelope(pending, target["revision"])
        state = "expired" if pending["expires_ms"] <= now else "superseded"
        db.execute("UPDATE offers SET state = ? WHERE seq = ?", (state, pending["seq"]))
        events.record(db, slug, now, f"offer_{state}", node=node, seq=pending["seq"])
    if target is None:
        return {"kind": "idle", "reason": "no_target"}
    latest = db.execute(
        """SELECT seq FROM offers WHERE slug = ? AND node = ? AND state = 'applied'
           AND release = ? AND override IS ? ORDER BY seq DESC LIMIT 1""",
        (slug, node, target["id"], desired),
    ).fetchone()
    if latest:
        uncertain = db.execute(
            """SELECT 1 FROM offers WHERE slug = ? AND node = ? AND seq > ?
               AND NOT (release = ? AND override IS ?) AND state IN ('expired', 'superseded', 'applied') LIMIT 1""",
            (slug, node, latest["seq"], target["id"], desired),
        ).fetchone()
        if uncertain is None:
            return {"kind": "idle", "reason": "current", "release": target["id"]}
    rejected = db.execute(
        "SELECT 1 FROM offers WHERE slug = ? AND node = ? AND release = ? AND override IS ? AND state = 'rejected'",
        (slug, node, target["id"], desired),
    ).fetchone()
    if rejected:
        return {"kind": "idle", "reason": "rejected", "release": target["id"]}
    revision = revisions.get(db, slug, target["revision"])
    if override is not None:
        try:
            payload = overrides.compose(revision, subscriber, override["patch"])
        except Rejected as exc:
            raise conflict("override_incompatible", f"单端覆盖无法适用于当前目标：{exc}") from exc
        expires = min(now + ttl_ms, override["expires_ms"])
    else:
        _, _, payload = wire.compile_for(revision["base"], revision["layers"], subscriber["tags"], subscriber["wire"])
        expires = now + ttl_ms
    seq = db.execute(
        """INSERT INTO offers(slug, node, release, override, sha256, payload, issued_ms, expires_ms, state)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'open')""",
        (slug, node, target["id"], desired, wire.digest(payload), payload, now, expires),
    ).lastrowid
    detail = dict(node=node, seq=seq, release=target["id"], revision=target["revision"])
    if desired is not None:
        detail["override"] = desired
    events.record(db, slug, now, "offer_issued", **detail)
    return _envelope(get_owned(db, slug, node, seq), revision["id"])
