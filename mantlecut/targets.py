from . import channels, revisions, subscribers, wire


def active(db, slug):
    row = db.execute("SELECT * FROM releases WHERE slug = ? AND stage IN ('trial', 'wide')", (slug,)).fetchone()
    return dict(row) if row else None


def for_node(db, slug, node):
    current = active(db, slug)
    if current:
        seat = db.execute("SELECT trial FROM seats WHERE release = ? AND node = ?", (current["id"], node)).fetchone()
        if seat and (seat["trial"] or current["stage"] == "wide"):
            return current
    stable = channels.get(db, slug)["stable_release"]
    if stable is None:
        return None
    return dict(db.execute("SELECT * FROM releases WHERE id = ?", (stable,)).fetchone())


def resolve(db, slug, node, now):
    """端在 now 时刻的目标以及按实际适用标签编译的制品。

    返回 (release, tags, payload, sha256)。不改变席位冻结：冻结仍以发布启动时的
    端身份为准，标签只决定该席位当前应下发的字节。
    """
    subscriber = subscribers.get(db, slug, node)
    tags = subscribers.effective_tags(db, slug, node, now)
    release = for_node(db, slug, node)
    if release is None:
        return None, tags, None, None
    revision = revisions.get(db, slug, release["revision"])
    _, _, payload = wire.compile_for(revision["base"], revision["layers"], tags, subscriber["wire"])
    return release, tags, payload, wire.digest(payload)
