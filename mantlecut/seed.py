import base64
import json

from . import channels, offers, receipts, revisions, rollout, subscribers

SLUG = "carbon-ridge"
DEFAULT_CONFIG = {"poll_ms": 2000, "flush_ms": 8000, "inflight": 64, "burst": 24, "upstream": "collector-main", "sampling": 100}
NODES = {
    "agate-west": ({"site": "west", "tier": "edge"}, 1),
    "fir-remote": ({"site": "west", "tier": "edge"}, 2),
    "ember-fan": ({"site": "south", "tier": "core"}, 2),
    "moraine-hub": ({"site": "south", "tier": "core"}, 1),
    "reed-aux": ({"site": "north", "tier": "edge"}, 2),
}
# 只有部分端开通证明回报，且可回报字段不同。
ATTEST = {"fir-remote": ["inflight", "burst"], "ember-fan": ["poll_ms", "flush_ms", "inflight", "burst"]}


def _reported(subscriber, offer):
    """演示数据按端范围回报；某端故意漏报部分字段，用于展示证据范围。"""
    if not subscriber["attest"]:
        return None
    delivered = json.loads(base64.b64decode(offer["body_b64"]).decode("utf-8"))
    return {name: delivered[name] for name in subscriber["attest"] if name in delivered}


def key(node):
    return f"mantlecut-demo-{node}"


def seed(storage):
    with storage.transaction(write=True) as (db, now):
        if db.execute("SELECT 1 FROM channels LIMIT 1").fetchone():
            return False
        channels.create(db, now, SLUG, "脊线采集")
        for node, (tags, protocol) in NODES.items():
            subscribers.register(db, now, SLUG, node, tags, protocol, attest_scope=ATTEST.get(node), demo_key=key(node))
        layers = [{"id": "west-colder", "priority": 10, "when": {"site": "west"}, "patch": {"sampling": 70}}]
        initial = revisions.create(db, now, SLUG, "稳态 · 主采集窗口", DEFAULT_CONFIG, layers)
        revisions.seal(db, now, SLUG, initial["id"], initial["generation"])
        first = rollout.start(db, now, SLUG, initial["id"], 100)
        for node in NODES:
            subscriber = subscribers.get(db, SLUG, node)
            offer = offers.pull(db, now, subscriber, 45000)
            receipts.accept(db, now, subscriber, offer["seq"], offer["sha256"], "applied", None, _reported(subscriber, offer))
        rollout.advance(db, now, SLUG, first["id"], "widen")
        rollout.advance(db, now, SLUG, first["id"], "settle")
        north_layer = {"id": "north-batch", "priority": 20, "when": {"site": "north"}, "patch": {"burst": 32, "compression": "gzip"}}
        candidate = revisions.create(db, now, SLUG, "北区压缩试发", DEFAULT_CONFIG, layers + [north_layer])
        revisions.seal(db, now, SLUG, candidate["id"], candidate["generation"])
        second = rollout.start(db, now, SLUG, candidate["id"], 40)
        first_trial = next(seat for seat in second["seats"] if seat["trial"])
        subscriber = subscribers.get(db, SLUG, first_trial["node"])
        offer = offers.pull(db, now, subscriber, 45000)
        receipts.accept(db, now, subscriber, offer["seq"], offer["sha256"], "applied", None, _reported(subscriber, offer))
        draft_layer = {"id": "south-window", "priority": 30, "when": {"site": "south"}, "patch": {"flush_ms": 12000}}
        revisions.create(db, now, SLUG, "南区延长批量窗口", DEFAULT_CONFIG, layers + [draft_layer])
        return True
