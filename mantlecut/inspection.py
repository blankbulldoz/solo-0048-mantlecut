from . import channels, events, offers, revisions, rollout, subscribers, targets

OFFER_KINDS = ("offer_issued", "offer_resent", "offer_expired", "offer_superseded", "receipt_recorded", "receipt_replayed")
DECISION_KINDS = ("release_wide", "release_stable", "release_withdrawn")
_STATE_AFTER = {"offer_issued": "open", "offer_expired": "expired", "offer_superseded": "superseded"}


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


def _horizon(db, slug, as_of):
    current = events.horizon(db, slug)
    return current if as_of is None else min(as_of, current)


def _fold_state(trail):
    state = None
    for event in trail:
        if event["kind"] == "receipt_recorded":
            state = event["detail"]["result"]
        else:
            state = _STATE_AFTER.get(event["kind"], state)
    return state


def _receipts(db, seqs):
    marks = ", ".join("?" for _ in seqs)
    rows = db.execute(f"SELECT seq, sha256, result, reason, received_ms FROM receipts WHERE seq IN ({marks})", tuple(seqs))
    return {row["seq"]: dict(row) for row in rows.fetchall()}


def _trails(db, slug, as_of, seqs):
    trails = {seq: [] for seq in seqs}
    for event in events.activity(db, slug, as_of, OFFER_KINDS):
        seq = event["detail"].get("seq")
        if seq in trails:
            trails[seq].append(event)
    return trails


def _context(offer, trail, receipt):
    recorded = any(event["kind"] == "receipt_recorded" for event in trail)
    return {**offer, "state": _fold_state(trail), "receipt": receipt if recorded else None}


def audit_page(db, slug, before, as_of=None):
    channels.get(db, slug)
    as_of = _horizon(db, slug, as_of)
    page = events.list_events(db, slug, before, as_of)
    seqs = {event["detail"].get("seq") for event in page["events"]}
    seqs.discard(None)
    contexts = {}
    if seqs:
        found = offers.for_seqs(db, slug, seqs)
        receipts = _receipts(db, seqs)
        for seq, trail in _trails(db, slug, as_of, seqs).items():
            if seq in found:
                contexts[seq] = _context(found[seq], trail, receipts.get(seq))
    enriched = [dict(event, offer=contexts.get(event["detail"].get("seq"))) for event in page["events"]]
    return {"events": enriched, "next_before": page["next_before"], "as_of": as_of}


def offer_chain(db, slug, seq, as_of=None):
    offer = offers.get(db, slug, seq)
    as_of = _horizon(db, slug, as_of)
    trail = _trails(db, slug, as_of, {seq})[seq]
    receipt_event = next((event for event in trail if event["kind"] == "receipt_recorded"), None)
    decisions = []
    if receipt_event:
        for event in events.activity(db, slug, as_of, DECISION_KINDS):
            if event["id"] > receipt_event["id"] and event["detail"].get("release") == offer["release"]:
                decisions.append(event)
    return {
        "offer": _context(offer, trail, _receipts(db, {seq}).get(seq)),
        "activity": trail,
        "decisions": decisions,
        "as_of": as_of,
    }
