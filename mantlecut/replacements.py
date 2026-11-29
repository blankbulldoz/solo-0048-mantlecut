from . import cohorts, events, revisions, subscribers, targets, wire
from .errors import Rejected, conflict
from .inputs import identifier

COLUMNS = ("id", "release", "rank", "from_node", "to_node", "at_ms",
           "old_offer_seq", "old_offer_state", "old_receipt_seq", "old_receipt_result")


def _records(db, slug, where, params):
    return [dict(row) for row in db.execute(
        f"SELECT {', '.join(COLUMNS)} FROM seat_replacements WHERE slug = ? AND ({where}) ORDER BY id", (slug, *params)
    )]


def for_release(db, slug, release):
    return _records(db, slug, "release = ?", (release,))


def listing(db, slug):
    return [dict(row) for row in db.execute(
        f"SELECT {', '.join(COLUMNS)} FROM seat_replacements WHERE slug = ? ORDER BY id", (slug,)
    )]


def history(db, slug, node):
    return _records(db, slug, "from_node = ? OR to_node = ?", (node, node))


def _evidence(db, slug, node, release):
    offer = db.execute(
        "SELECT seq, state FROM offers WHERE slug = ? AND node = ? AND release = ? ORDER BY seq DESC LIMIT 1",
        (slug, node, release),
    ).fetchone()
    receipt = db.execute(
        """SELECT o.seq, a.result FROM offers o JOIN receipts a ON a.seq = o.seq
           WHERE o.slug = ? AND o.node = ? AND o.release = ? ORDER BY o.seq DESC LIMIT 1""",
        (slug, node, release),
    ).fetchone()
    return offer, receipt


def replace(db, now, slug, release, node, successor):
    from . import rollout

    current = rollout.status(db, slug, release)
    if current["stage"] not in ("trial", "wide"):
        raise conflict("release_stage", "只能在试发或扩大阶段替换席位")
    seat = next((item for item in cohorts.status(db, release) if item["node"] == node), None)
    if seat is None or not (seat["trial"] or current["stage"] == "wide"):
        raise conflict("not_a_seat", "该订阅端不在本发布当前生效的席位中")
    identifier(successor, "接替端 ID")
    if successor == node:
        raise conflict("same_subscriber", "接替端须使用新的订阅端 ID")
    replacement = subscribers.get(db, slug, successor)
    if replacement["paused"]:
        raise conflict("successor_paused", "接替端须先恢复取件")
    if replacement["tags"] != subscribers.get(db, slug, node)["tags"]:
        raise conflict("successor_tags_mismatch", "接替端须使用与退役端相同的站点标签")
    if db.execute("SELECT 1 FROM seats WHERE release = ? AND node = ?", (release, successor)).fetchone():
        raise conflict("seat_taken", "接替端已在本轮席位中")
    if db.execute("SELECT 1 FROM seat_replacements WHERE release = ? AND from_node = ?", (release, successor)).fetchone():
        raise conflict("retired_subscriber", "已退役的订阅端不能在同一轮重新接手")
    revision = revisions.get(db, slug, current["revision"])
    try:
        wire.compile_for(revision["base"], revision["layers"], replacement["tags"], replacement["wire"])
    except Rejected as exc:
        raise conflict("successor_incompatible", f"接替端 {successor} 无法使用本轮版本：{exc}") from exc
    open_row = db.execute(
        "SELECT seq, expires_ms FROM offers WHERE slug = ? AND node = ? AND state = 'open'", (slug, node),
    ).fetchone()
    if open_row and open_row["expires_ms"] <= now:
        db.execute("UPDATE offers SET state = 'expired' WHERE seq = ?", (open_row["seq"],))
    db.execute("UPDATE seats SET node = ? WHERE release = ? AND node = ?", (successor, release, node))
    targets.invalidate_wrong_offers(db, slug)
    offer, receipt = _evidence(db, slug, node, release)
    db.execute(
        """INSERT INTO seat_replacements(release, slug, rank, trial, from_node, to_node, at_ms,
             old_offer_seq, old_offer_state, old_receipt_seq, old_receipt_result)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (release, slug, seat["rank"], int(seat["trial"]), node, successor, now,
         offer["seq"] if offer else None, offer["state"] if offer else None,
         receipt["seq"] if receipt else None, receipt["result"] if receipt else None),
    )
    events.record(db, slug, now, "seat_replaced", release=release, rank=seat["rank"],
                  retired=node, successor=successor,
                  old_offer_seq=offer["seq"] if offer else None,
                  old_offer_state=offer["state"] if offer else None,
                  old_receipt_seq=receipt["seq"] if receipt else None,
                  old_receipt_result=receipt["result"] if receipt else None)
    return rollout.status(db, slug, release)
