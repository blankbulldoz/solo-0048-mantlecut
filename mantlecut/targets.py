from . import channels


def active(db, slug):
    row = db.execute("SELECT * FROM releases WHERE slug = ? AND stage IN ('trial', 'wide')", (slug,)).fetchone()
    return dict(row) if row else None


def for_node(db, slug, node):
    current = active(db, slug)
    if current:
        seat = db.execute(
            """SELECT s.step FROM seats s
               WHERE s.release = ? AND s.node = ? AND s.step IS NOT NULL
                 AND s.step <= (SELECT COALESCE(MAX(w.step), 0) FROM widen_steps w WHERE w.release = ?)""",
            (current["id"], node, current["id"]),
        ).fetchone()
        if seat:
            return current
    stable = channels.get(db, slug)["stable_release"]
    if stable is None:
        return None
    return dict(db.execute("SELECT * FROM releases WHERE id = ?", (stable,)).fetchone())
