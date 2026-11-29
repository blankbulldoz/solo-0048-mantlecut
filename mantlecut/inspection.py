from . import channels, events, offers, revisions, rollout, subscribers, targets


def overview(db, slug, now=None):
    return {
        "channel": channels.get(db, slug), "active": targets.active(db, slug),
        "revisions": revisions.list_revisions(db, slug), "releases": rollout.listing(db, slug),
        "subscribers": subscribers.list_subscribers(db, slug, now=now),
    }


def subscriber_state(db, now, slug, node):
    subscriber = subscribers.get(db, slug, node)
    applied = subscribers.effective(db, subscriber, now)
    target = targets.for_node(db, slug, node) if not subscriber["paused"] else None
    return {
        "subscriber": subscribers.public(subscriber), "effective": subscribers.public(applied),
        "target": target, "tags": subscribers.explain_tags(db, now, subscriber),
        "offers": offers.list_offers(db, slug, node, now),
    }


def tag_explanation(db, now, slug, node):
    return subscribers.explain_tags(db, now, subscribers.get(db, slug, node))


def audit_page(db, slug, before):
    channels.get(db, slug)
    return events.list_events(db, slug, before)
