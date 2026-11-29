from . import channels


def active(db, slug):
    row = db.execute("SELECT * FROM releases WHERE slug = ? AND stage IN ('trial', 'wide')", (slug,)).fetchone()
    return dict(row) if row else None


def seats(db, release):
    return {row["node"]: row for row in db.execute("SELECT node, rank, trial FROM seats WHERE release = ?", (release,))}


def for_node(db, slug, node):
    current = active(db, slug)
    if current:
        seat = seats(db, current["id"]).get(node)
        if seat and (seat["trial"] or current["stage"] == "wide"):
            return current
    stable = channels.get(db, slug)["stable_release"]
    if stable is None:
        return None
    return dict(db.execute("SELECT * FROM releases WHERE id = ?", (stable,)).fetchone())


def invalidate_wrong_offers(db, slug):
    for row in db.execute("SELECT seq, node, release FROM offers WHERE slug = ? AND state = 'open'", (slug,)).fetchall():
        desired = for_node(db, slug, row["node"])
        if desired is None or row["release"] != desired["id"]:
            db.execute("UPDATE offers SET state = 'superseded' WHERE seq = ?", (row["seq"],))
