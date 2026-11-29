import hmac
import json
import secrets

from . import channels, events, wire
from .documents import canonical
from .errors import Rejected, conflict, missing
from .inputs import identifier, integer, labels


def get(db, slug, node):
    row = db.execute("SELECT * FROM subscribers WHERE slug = ? AND node = ?", (slug, node)).fetchone()
    if row is None:
        raise missing("订阅端")
    return dict(row, tags=json.loads(row["tags"]), paused=bool(row["paused"]))


def public(subscriber):
    return {k: v for k, v in subscriber.items() if k != "key_sha256"}


def list_subscribers(db, slug, *, active_only=False):
    rows = db.execute("SELECT * FROM subscribers WHERE slug = ? AND (? = 0 OR paused = 0) ORDER BY node", (slug, active_only))
    return [public(dict(row, tags=json.loads(row["tags"]), paused=bool(row["paused"]))) for row in rows]


def _versions(db, slug):
    """当前稳态与在途发布，带 `stable` 标记。

    晚登记端不会插入试发冻结席位（即便发布已扩大），所以只有稳态是它登记后立刻会领到的版本；
    本轮版本会随切稳成为它的稳态，因此也要在登记时报告它能否表达。
    """
    rows = db.execute(
        """SELECT DISTINCT v.base, v.layers, r.id, c.stable_release FROM releases r
           JOIN revisions v ON v.id = r.revision JOIN channels c ON c.slug = r.slug
           WHERE r.slug = ? AND (r.id = c.stable_release OR r.stage IN ('trial', 'wide')) ORDER BY r.id""",
        (slug,),
    ).fetchall()
    return [
        (row["id"], row["id"] == row["stable_release"], json.loads(row["base"]), json.loads(row["layers"]))
        for row in rows
    ]


def _compatibility_gaps(db, slug, tags, protocol):
    """该端尚未能表达的在途版本及字段，供登记响应和发布视图提前展示。

    新端不在冻结席位内，所以在途版本只会随本轮切稳成为它的稳态（`reach` 为 `settle`）。
    """
    gaps = []
    for number, stable, base, layers in _versions(db, slug):
        if stable:
            continue
        gap = wire.readiness(base, layers, tags, protocol)
        if gap is not None:
            gaps.append(dict(gap, release=number, reach="settle"))
    return gaps


def _check_current_versions(db, slug, node, tags, protocol):
    """只拦住登记后立刻会领到的稳态；随切稳才到达的版本由切稳门槛核对。"""
    for number, stable, base, layers in _versions(db, slug):
        if not stable:
            continue
        gap = wire.readiness(base, layers, tags, protocol)
        if gap is not None:
            raise conflict("subscriber_incompatible", f"订阅端 {node} 无法使用当前稳态 #{number}：{gap['message']}")


def register(db, now, slug, node, tags, protocol, *, demo_key=None):
    channels.get(db, slug)
    identifier(node, "订阅端 ID")
    tags = labels(tags)
    protocol = integer(protocol, 1, 2, "协议代际")
    if db.execute("SELECT 1 FROM subscribers WHERE slug = ? AND node = ?", (slug, node)).fetchone():
        raise conflict("duplicate_subscriber", "同一配置线已有该订阅端")
    _check_current_versions(db, slug, node, tags, protocol)
    key = demo_key or secrets.token_urlsafe(30)
    db.execute(
        "INSERT INTO subscribers(slug, node, tags, wire, key_sha256) VALUES (?, ?, ?, ?, ?)",
        (slug, node, canonical(tags), protocol, wire.digest(key.encode())),
    )
    gaps = _compatibility_gaps(db, slug, tags, protocol)
    events.record(db, slug, now, "subscriber_registered", node=node, wire=protocol, tags=tags)
    if gaps:
        events.record(db, slug, now, "subscriber_not_ready", node=node, gaps=gaps)
    return dict(public(get(db, slug, node)), key=key, not_ready=gaps)


def change_pause(db, now, slug, node, paused):
    subscriber = get(db, slug, node)
    if not isinstance(paused, bool):
        raise Rejected("invalid_pause", "paused 使用布尔值")
    if subscriber["paused"] != paused:
        db.execute("UPDATE subscribers SET paused = ? WHERE slug = ? AND node = ?", (paused, slug, node))
        if paused:
            db.execute("UPDATE offers SET state = 'superseded' WHERE slug = ? AND node = ? AND state = 'open'", (slug, node))
        events.record(db, slug, now, "subscriber_paused" if paused else "subscriber_resumed", node=node)
    return public(get(db, slug, node))


def authenticate(db, slug, node, key):
    try:
        subscriber = get(db, slug, node)
    except Rejected as exc:
        if exc.status != 404:
            raise
        subscriber = None
    key_hash = wire.digest(key.encode("utf-8"))
    expected = subscriber["key_sha256"] if subscriber else "0" * 64
    known = hmac.compare_digest(key_hash, expected)
    if not key or subscriber is None or not known:
        raise Rejected("invalid_key", "订阅端凭据无效", 401)
    return subscriber
