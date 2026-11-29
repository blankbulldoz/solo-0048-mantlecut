from . import deliveries, offers, receipts, subscribers
from .errors import missing


def change(db, now, path, key, data, ttl_ms):
    match path:
        case [slug, node, "pull"]:
            subscriber = subscribers.authenticate(db, slug, node, key)
            return offers.pull(db, now, subscriber, ttl_ms)
        case [slug, node, "receipts"]:
            subscriber = subscribers.authenticate(db, slug, node, key)
            return receipts.accept(db, now, subscriber, data.get("seq"), data.get("sha256"), data.get("result"), data.get("reason"))
        case [slug, node, "deliveries"]:
            subscriber = subscribers.authenticate(db, slug, node, key)
            return deliveries.build(db, now, subscriber["slug"], subscriber["node"])
        case [slug, node, "delivery-results"]:
            subscriber = subscribers.authenticate(db, slug, node, key)
            return deliveries.accept(db, now, subscriber["slug"], subscriber["node"], data.get("content"))
        case _:
            raise missing("代理接口")
