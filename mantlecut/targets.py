from . import channels, joint


def active(db, slug):
    row = db.execute("SELECT * FROM releases WHERE slug = ? AND stage IN ('trial', 'wide')", (slug,)).fetchone()
    return dict(row) if row else None


def for_node(db, slug, node):
    current = active(db, slug)
    if current:
        seat = db.execute("SELECT trial FROM seats WHERE release = ? AND node = ?", (current["id"], node)).fetchone()
        if seat and (seat["trial"] or current["stage"] == "wide"):
            target = current
        else:
            target = None
    else:
        target = None
    if target is None:
        stable = channels.get(db, slug)["stable_release"]
        if stable is None:
            return None
        target = dict(db.execute("SELECT * FROM releases WHERE id = ?", (stable,)).fetchone())
    # 联发滚动期，采集线按端闸门决定是否真正下发新批量。
    return joint.resolve_collect_target(db, slug, node, target)
