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
    delivery = None
    if target is not None:
        revision = revisions.get(db, slug, target["revision"])
        outcome = wire.usable(revision["base"], revision["layers"], subscriber["tags"],
                              subscriber["wire"], subscriber["capabilities"])
        delivery = {"usable": outcome["usable"], "error": outcome.get("error"), "message": outcome.get("message"),
                    "compression": outcome["effective"].get("compression", "off"), "burst": outcome["effective"]["burst"]}
    return {"subscriber": subscribers.public(subscriber), "target": target, "delivery": delivery,
            "offers": offers.list_offers(db, slug, node, now)}


def audit_page(db, slug, before):
    channels.get(db, slug)
    return events.list_events(db, slug, before)
