from . import bases, offers, receipts, subscribers
from .errors import Rejected, missing
from .inputs import flag


def change(db, now, path, key, data, ttl_ms):
    match path:
        case [slug, node, "pull"]:
            subscriber = subscribers.authenticate(db, slug, node, key)
            basis = data.get("basis")
            if basis is not None and not isinstance(basis, str):
                raise Rejected("invalid_basis", "basis 应为 64 位小写十六进制摘要")
            return offers.pull(db, now, subscriber, ttl_ms, basis=basis, delta=flag(data.get("delta"), True, "delta"))
        case [slug, node, "bases"]:
            subscriber = subscribers.authenticate(db, slug, node, key)
            return {"kind": "bases", "node": node, "bases": bases.stock(db, slug, node)}
        case [slug, node, "receipts"]:
            subscriber = subscribers.authenticate(db, slug, node, key)
            return receipts.accept(db, now, subscriber, data.get("seq"), data.get("sha256"), data.get("result"), data.get("reason"))
        case _:
            raise missing("代理接口")
