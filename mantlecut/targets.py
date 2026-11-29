from . import channels, cohorts


def active(db, slug):
    row = db.execute("SELECT * FROM releases WHERE slug = ? AND stage IN ('scheduled', 'trial', 'wide')", (slug,)).fetchone()
    return dict(row) if row else None


def for_node(db, slug, node):
    current = active(db, slug)
    if current:
        seat = db.execute("SELECT trial FROM seats WHERE release = ? AND node = ?", (current["id"], node)).fetchone()
        eligible = bool(seat) and (seat["trial"] or current["stage"] == "wide")
        # 试发阶段错过激活窗口的端退回稳态；扩大后重新纳入本轮适用范围。
        missed = current["stage"] == "trial" and node in cohorts.missed_nodes(db, current["id"])
        if eligible and not missed:
            return current
    stable = channels.get(db, slug)["stable_release"]
    if stable is None:
        return None
    return dict(db.execute("SELECT * FROM releases WHERE id = ?", (stable,)).fetchone())
