from . import channels, events, offers, revisions, rollout, subscribers, targets, wire


def overview(db, slug):
    return {
        "channel": channels.get(db, slug), "active": targets.active(db, slug),
        "revisions": revisions.list_revisions(db, slug), "releases": rollout.listing(db, slug),
        "subscribers": subscribers.list_subscribers(db, slug),
    }


def subscriber_state(db, now, slug, node):
    subscriber = subscribers.get(db, slug, node)
    target = targets.for_node(db, slug, node) if not subscriber["paused"] else None
    gaps = []
    active = targets.active(db, slug)
    if active is not None:
        seat = db.execute("SELECT trial FROM seats WHERE release = ? AND node = ?", (active["id"], node)).fetchone()
        revision = revisions.get(db, slug, active["revision"])
        gap = wire.readiness(revision["base"], revision["layers"], subscriber["tags"], subscriber["wire"])
        if gap is not None:
            # 已在冻结席位内且已扩大时可立即领取；其余端（含晚登记）要等切稳才拿到。
            reach = "now" if seat is not None and (seat["trial"] or active["stage"] == "wide") else "settle"
            gaps.append(dict(gap, release=active["id"], reach=reach))
    return {
        "subscriber": subscribers.public(subscriber), "target": target,
        "offers": offers.list_offers(db, slug, node, now), "gaps": gaps,
    }


def audit_page(db, slug, before):
    channels.get(db, slug)
    return events.list_events(db, slug, before)
