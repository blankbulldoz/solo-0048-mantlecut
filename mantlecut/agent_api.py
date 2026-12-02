from . import longpoll, offers, receipts, subscribers
from .errors import missing


def change(db, now, path, key, data, ttl_ms):
    match path:
        case [slug, node, "pull"]:
            subscriber = subscribers.authenticate(db, slug, node, key)
            return offers.pull(db, now, subscriber, ttl_ms)
        case [slug, node, "receipts"]:
            subscriber = subscribers.authenticate(db, slug, node, key)
            return receipts.accept(db, now, subscriber, data.get("seq"), data.get("sha256"), data.get("result"), data.get("reason"))
        case _:
            raise missing("代理接口")


def pull_wait(storage, hub, ttl_ms, slug, node, key, options):
    """带等待意愿的领取：鉴权使用独立短事务，挂起期间不占用请求事务。"""
    with storage.transaction() as (db, _now):
        subscriber = subscribers.authenticate(db, slug, node, key)
    return longpoll.wait_pull(storage, hub, subscriber, ttl_ms, options)
