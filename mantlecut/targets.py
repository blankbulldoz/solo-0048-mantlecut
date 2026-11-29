from . import channels


def active(db, slug):
    row = db.execute("SELECT * FROM releases WHERE slug = ? AND stage IN ('trial', 'wide')", (slug,)).fetchone()
    return dict(row) if row else None


def _release(db, number):
    return dict(db.execute("SELECT * FROM releases WHERE id = ?", (number,)).fetchone())


def for_node(db, slug, node):
    current = active(db, slug)
    if current:
        seat = db.execute(
            "SELECT trial, withdrawn_ms FROM seats WHERE release = ? AND node = ?", (current["id"], node)
        ).fetchone()
        if seat and seat["withdrawn_ms"] is None and (seat["trial"] or current["stage"] == "wide"):
            return current
    # 站点撤回到稳态后，在该轮收尾时沿用它撤回前固定的稳态；下一轮开始即重新按线稳态处理。
    newest = db.execute("SELECT MAX(id) AS id FROM releases WHERE slug = ?", (slug,)).fetchone()["id"]
    latest = db.execute(
        "SELECT release, pin_release FROM seats WHERE slug = ? AND node = ? ORDER BY release DESC LIMIT 1", (slug, node)
    ).fetchone()
    if latest and latest["pin_release"] is not None and latest["release"] == newest:
        return _release(db, latest["pin_release"])
    stable = channels.get(db, slug)["stable_release"]
    if stable is None:
        return None
    return _release(db, stable)
