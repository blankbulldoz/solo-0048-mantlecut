from . import channels, events, lineage, offers, revisions, rollout, subscribers, targets


def overview(db, slug):
    return {
        "channel": channels.get(db, slug), "active": targets.active(db, slug),
        "revisions": revisions.list_revisions(db, slug), "releases": rollout.listing(db, slug),
        "subscribers": subscribers.list_subscribers(db, slug),
    }


def subscriber_state(db, now, slug, node):
    subscriber = subscribers.get(db, slug, node)
    target = targets.for_node(db, slug, node) if not subscriber["paused"] else None
    return {"subscriber": subscribers.public(subscriber), "target": target, "offers": offers.list_offers(db, slug, node, now)}


def audit_page(db, slug, before):
    channels.get(db, slug)
    return events.list_events(db, slug, before)


def lineage_state(db, slug):
    channel = lineage.get_channel(db, slug)
    parent = None
    if channel["parent_slug"]:
        parent = channels.get(db, channel["parent_slug"])
        parent["overrides"] = None
        parent_revisions = revisions.list_revisions(db, parent["slug"])
        parent = {"channel": parent, "sealed_revisions": [r for r in parent_revisions if r["signature"]]}
    return {
        "channel": channel,
        "parent_slug": channel["parent_slug"],
        "overrides": channel["overrides"],
        "parent": parent,
    }
