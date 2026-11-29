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


def list_subscribers(db, slug, *, active_only=False, now=None):
    rows = db.execute("SELECT * FROM subscribers WHERE slug = ? AND (? = 0 OR paused = 0) ORDER BY node", (slug, active_only))
    result = []
    for row in rows:
        subscriber = dict(row, tags=json.loads(row["tags"]), paused=bool(row["paused"]))
        if now is not None:
            subscriber = effective(db, subscriber, now)
        result.append(public(subscriber))
    return result


def _tag_chain(db, slug, node, *, include_canceled=False):
    canceled = "" if include_canceled else "AND canceled_ms IS NULL "
    return [dict(row) for row in db.execute(
        f"""SELECT * FROM tag_changes WHERE slug = ? AND node = ? {canceled}
            ORDER BY effective_ms, id""",
        (slug, node),
    )]


def effective_tags(db, slug, node, now):
    """标签在 now 时刻的实际适用值：从已落账值起套用所有已到点且未撤回的计划。"""
    value = get(db, slug, node)["tags"]
    for change in _tag_chain(db, slug, node):
        if change["effective_ms"] <= now:
            value = json.loads(change["tags"])
    return value


def planned_tags(db, slug, node):
    """计划链的最终值；没有未生效计划时即当前适用值。"""
    chain = _tag_chain(db, slug, node)
    return json.loads(chain[-1]["tags"]) if chain else get(db, slug, node)["tags"]


def effective(db, subscriber, now):
    """返回以实际适用标签编译的订阅端视图，身份字段保持不变。"""
    subscriber = dict(subscriber)
    subscriber["tags"] = effective_tags(db, subscriber["slug"], subscriber["node"], now)
    return subscriber


def tag_states(db, slug, node):
    """该端在计划链上会呈现的每种标签取值，用于持续核对协议可表达性。"""
    states = [get(db, slug, node)["tags"]]
    states.extend(json.loads(change["tags"]) for change in _tag_chain(db, slug, node))
    unique = []
    seen = set()
    for state in states:
        key = canonical(state)
        if key not in seen:
            seen.add(key)
            unique.append(state)
    return unique


def current_releases(db, slug):
    return [dict(row) for row in db.execute(
        """SELECT r.id, r.revision, v.base, v.layers FROM releases r
           JOIN revisions v ON v.id = r.revision JOIN channels c ON c.slug = r.slug
           WHERE r.slug = ? AND (r.id = c.stable_release OR r.stage IN ('trial', 'wide')) ORDER BY r.id""",
        (slug,),
    )]


def _payload(db, release, tags, protocol):
    row = db.execute(
        "SELECT v.base, v.layers FROM releases r JOIN revisions v ON v.id = r.revision WHERE r.id = ?",
        (release,),
    ).fetchone()
    return wire.compile_for(json.loads(row["base"]), json.loads(row["layers"]), tags, protocol)[2]


def _digest(db, release, tags, protocol):
    try:
        return wire.digest(_payload(db, release, tags, protocol))
    except Rejected:
        return None


def _check_current_versions(db, slug, node, tags, protocol):
    for row in current_releases(db, slug):
        try:
            wire.compile_for(json.loads(row["base"]), json.loads(row["layers"]), tags, protocol)
        except Rejected as exc:
            raise conflict("subscriber_incompatible", f"订阅端 {node} 无法使用现行版本 #{row['id']}：{exc}") from exc


def _check_tag_states(db, slug, node, states, protocol):
    for row in current_releases(db, slug):
        for tags in states:
            try:
                wire.compile_for(json.loads(row["base"]), json.loads(row["layers"]), tags, protocol)
            except Rejected as exc:
                raise conflict("subscriber_incompatible", f"订阅端 {node} 在计划标签下无法使用现行版本 #{row['id']}：{exc}") from exc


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
    events.record(db, slug, now, "subscriber_registered", node=node, wire=protocol, tags=tags)
    return dict(public(get(db, slug, node)), key=key)


def schedule_tags(db, now, slug, node, tags, effective_ms):
    """为已登记端排入一次计划内的标签改动；身份、密钥和已记回执保持不变。"""
    channels.get(db, slug)
    subscriber = get(db, slug, node)
    tags = labels(tags)
    effective_ms = integer(effective_ms, 1, 2**63 - 1, "生效时间")
    if effective_ms <= now:
        raise conflict("tags_effective_time", "计划中的标签改动须晚于当前时间")
    chain = _tag_chain(db, slug, node)
    previous = json.loads(chain[-1]["tags"]) if chain else subscriber["tags"]
    if chain and effective_ms <= chain[-1]["effective_ms"]:
        raise conflict("tags_effective_order", "标签改动须晚于上一项计划的生效时间")
    if canonical(tags) == canonical(previous):
        raise conflict("tags_unchanged", "标签与计划中的当前值相同")
    _check_tag_states(db, slug, node, [previous, tags], subscriber["wire"])
    number = db.execute(
        """INSERT INTO tag_changes(slug, node, previous, tags, requested_ms, effective_ms)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (slug, node, canonical(previous), canonical(tags), now, effective_ms),
    ).lastrowid
    events.record(db, slug, now, "subscriber_tags_scheduled", node=node, change=number,
                  effective_ms=effective_ms, previous=previous, tags=tags)
    return explain_tags(db, now, get(db, slug, node))


def cancel_tag_change(db, now, slug, node, number):
    get(db, slug, node)
    chain = _tag_chain(db, slug, node)
    if not chain:
        raise missing("计划中的标签改动")
    latest = chain[-1]
    if latest["id"] != number:
        raise conflict("tags_change_order", "只能撤回最新一项尚未生效的标签改动")
    if latest["effective_ms"] <= now:
        raise conflict("tags_change_effective", "已生效的标签改动不能撤回")
    db.execute("UPDATE tag_changes SET canceled_ms = ? WHERE id = ?", (now, number))
    events.record(db, slug, now, "subscriber_tags_canceled", node=node, change=number,
                  effective_ms=latest["effective_ms"])
    return explain_tags(db, now, get(db, slug, node))


def _seat(db, slug, node):
    row = db.execute(
        """SELECT s.release, s.rank, s.trial, r.stage, r.started_ms
           FROM seats s JOIN releases r ON r.id = s.release
           WHERE s.slug = ? AND s.node = ?
           ORDER BY (r.stage IN ('trial', 'wide')) DESC, r.started_ms DESC, s.release DESC LIMIT 1""",
        (slug, node),
    ).fetchone()
    if row is None:
        return None
    return dict(row, trial=bool(row["trial"]))


def explain_tags(db, now, subscriber):
    """把席位冻结、计划生效与实际适用配置的时点放在同一份说明里。"""
    slug, node = subscriber["slug"], subscriber["node"]
    chain = _tag_chain(db, slug, node, include_canceled=True)
    from . import targets
    target = targets.for_node(db, slug, node)
    changes = []
    for row in chain:
        previous, tags = json.loads(row["previous"]), json.loads(row["tags"])
        canceled = row["canceled_ms"] is not None
        state = "canceled" if canceled else ("effective" if row["effective_ms"] <= now else "planned")
        before = _digest(db, target["id"], previous, subscriber["wire"]) if target else None
        after = _digest(db, target["id"], tags, subscriber["wire"]) if target else None
        changes.append({
            "change": row["id"], "previous": previous, "tags": tags, "state": state,
            "requested_ms": row["requested_ms"], "effective_ms": row["effective_ms"],
            "applied_ms": row["applied_ms"], "canceled_ms": row["canceled_ms"],
            "bytes_changed": None if before is None or after is None else before != after,
        })
    pending = [change for change in changes if change["state"] == "planned"]
    seat = _seat(db, slug, node)
    seat_info = None
    if seat:
        moved = [change for change in changes if change["state"] == "effective" and change["effective_ms"] > seat["started_ms"]]
        seat_info = {
            "release": seat["release"], "rank": seat["rank"], "trial": seat["trial"], "stage": seat["stage"],
            "frozen_ms": seat["started_ms"],
            "config_changed_ms": moved[-1]["effective_ms"] if moved else None,
            "next_change_ms": pending[0]["effective_ms"] if pending else None,
            "tags": effective_tags(db, slug, node, now),
        }
    return {
        "effective": effective_tags(db, slug, node, now),
        "settled": subscriber["tags"],
        "planned": planned_tags(db, slug, node),
        "next_effective_ms": pending[0]["effective_ms"] if pending else None,
        "changes": changes, "seat": seat_info,
    }


def change_timeline(db, slug, node):
    return [dict(row) for row in db.execute(
        """SELECT id, previous, tags, requested_ms, effective_ms, applied_ms
           FROM tag_changes WHERE slug = ? AND node = ? AND canceled_ms IS NULL
           ORDER BY effective_ms, id""",
        (slug, node),
    )]


def settle_tags(db, now, slug):
    """将已到生效点的计划落账：更新实际值、记审计、回收不再适用的未领件。"""
    due = [dict(row) for row in db.execute(
        """SELECT * FROM tag_changes WHERE slug = ? AND applied_ms IS NULL AND canceled_ms IS NULL
           AND effective_ms <= ? ORDER BY effective_ms, id""",
        (slug, now),
    )]
    from . import targets
    touched = []
    for row in due:
        db.execute("UPDATE tag_changes SET applied_ms = ? WHERE id = ?", (now, row["id"]))
        node = row["node"]
        subscriber = get(db, slug, node)
        new_tags = json.loads(row["tags"])
        db.execute("UPDATE subscribers SET tags = ? WHERE slug = ? AND node = ?", (canonical(new_tags), slug, node))
        target = targets.for_node(db, slug, node)
        before = _digest(db, target["id"], json.loads(row["previous"]), subscriber["wire"]) if target else None
        after = _digest(db, target["id"], new_tags, subscriber["wire"]) if target else None
        seat = _seat(db, slug, node)
        detail = dict(node=node, change=row["id"], effective_ms=row["effective_ms"],
                      bytes_changed=None if before is None or after is None else before != after)
        if seat and seat["release"] == (target["id"] if target else None):
            detail.update(release=seat["release"], rank=seat["rank"], trial=seat["trial"], frozen_ms=seat["started_ms"])
        events.record(db, slug, now, "subscriber_tags_effective", **detail)
        if node not in touched:
            touched.append(node)
    # 落账后按每个端的最终字节回收未领件，避免同批多项计划互相误伤。
    for node in touched:
        target = targets.for_node(db, slug, node)
        if target is None:
            continue
        _, _, _, after = targets.resolve(db, slug, node, now)
        for offer in db.execute(
            "SELECT seq, sha256 FROM offers WHERE slug = ? AND node = ? AND state = 'open'",
            (slug, node),
        ).fetchall():
            if offer["sha256"] != after:
                db.execute("UPDATE offers SET state = 'superseded' WHERE seq = ?", (offer["seq"],))
                events.record(db, slug, now, "offer_superseded", node=node, seq=offer["seq"], reason="tags_effective")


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
