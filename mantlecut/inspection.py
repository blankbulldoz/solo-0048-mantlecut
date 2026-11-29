import json

from . import channels, events, offers, revisions, rollout, site_blocks, subscribers, targets


def overview(db, slug):
    return {
        "channel": channels.get(db, slug), "active": targets.active(db, slug),
        "revisions": revisions.list_revisions(db, slug), "releases": rollout.listing(db, slug),
        "subscribers": subscribers.list_subscribers(db, slug), "sites": site_board(db, slug),
    }


def site_board(db, slug):
    channels.get(db, slug)
    policies = {item["site"]: item for item in site_blocks.list_sites(db, slug)}
    sites = sorted({json.loads(row["tags"]).get("site") for row in db.execute(
        "SELECT tags FROM subscribers WHERE slug = ?", (slug,))} - {None})
    board = []
    for site in sites:
        members = [dict(row, tags=json.loads(row["tags"])) for row in db.execute(
            "SELECT * FROM subscribers WHERE slug = ?", (slug,)) if json.loads(row["tags"]).get("site") == site]
        policy = policies.get(site)
        summary = site_blocks.evidence(db, slug, site, policy["enabled_ms"] if policy else 0)
        block = site_blocks.current(db, slug, site)
        board.append({
            "site": site, "nodes": summary["nodes"], "nodes_total": len(members),
            "distinct": summary["distinct"], "threshold": policy["threshold"] if policy else None,
            "disposition": policy["disposition"] if policy else None,
            "configured": policy is not None, "blocked": block is not None, "block": block,
        })
    return {"sites": board, "blocks": site_blocks.history(db, slug)}


def subscriber_state(db, now, slug, node):
    subscriber = subscribers.get(db, slug, node)
    target = targets.for_node(db, slug, node) if not subscriber["paused"] else None
    return {"subscriber": subscribers.public(subscriber), "target": target, "offers": offers.list_offers(db, slug, node, now)}


def audit_page(db, slug, before):
    channels.get(db, slug)
    return events.list_events(db, slug, before)
