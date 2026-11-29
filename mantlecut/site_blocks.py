"""按站点启用的自动停发。

一笔拒绝按“领取件摘要”认作一条证据：同一笔拒绝的重送不会增加计数，离线沉默
（没有领取或只有未回执的领取）也不计数。达到设定阈值后该站进入停发，站内代理
不再获得新的候选领取件；其他站点的目标与本站的稳态取件保持原样。

停发处置：
- ``expire``：保留在途候选领取件，允许其在到期前继续提交回执；到期后自然换号。
- ``revoke``：立即让在途候选领取件失效，代理再次领取时才会拿到替换件。
两种处置都会在停发记录中逐笔留痕，运维可据实际领取与回执选择。
"""

import json

from . import events
from .errors import Rejected, conflict, missing
from .inputs import integer


def site_of(subscriber):
    tags = subscriber["tags"]
    return json.loads(tags).get("site") if isinstance(tags, str) else tags.get("site")


def _block(db, slug, site):
    return db.execute(
        "SELECT * FROM site_blocks WHERE slug = ? AND site = ? AND released_ms IS NULL", (slug, site)
    ).fetchone()


def active_for(db, subscriber):
    site = site_of(subscriber)
    if site is None:
        return None
    return _block(db, subscriber["slug"], site)


def policy(db, slug, site):
    row = db.execute("SELECT * FROM site_policies WHERE slug = ? AND site = ?", (slug, site)).fetchone()
    if row is None:
        raise missing("站点策略")
    return dict(row)


def list_sites(db, slug):
    return [dict(row) for row in db.execute("SELECT * FROM site_policies WHERE slug = ? ORDER BY site", (slug,))]


def _rejections(db, slug, node, since):
    rows = db.execute(
        """SELECT o.seq, o.sha256, o.release, o.issued_ms, a.received_ms, a.reason
           FROM offers o JOIN receipts a ON a.seq = o.seq
           WHERE o.slug = ? AND o.node = ? AND o.candidate = 1 AND a.result = 'rejected'
           AND o.issued_ms >= ? ORDER BY o.seq""",
        (slug, node, since),
    ).fetchall()
    return [dict(row) for row in rows]


def evidence(db, slug, site, since=0):
    """按站点汇总候选领取件的独立拒绝证据。

    同一节点对同一份候选制品（摘要相同）只计一笔：换号重领后再次拒绝、或原样
    重送同一笔拒绝，都不会放大计数。不同节点拒绝同一制品仍各算独立证据。
    """
    members = [dict(row, tags=json.loads(row["tags"]))
               for row in db.execute("SELECT * FROM subscribers WHERE slug = ?", (slug,))]
    nodes = []
    counted = []
    seen = set()
    for member in sorted(members, key=lambda item: item["node"]):
        if member["tags"].get("site") != site:
            continue
        unique = []
        for item in _rejections(db, slug, member["node"], since):
            if (member["node"], item["sha256"]) in seen:
                continue
            seen.add((member["node"], item["sha256"]))
            unique.append(item)
        counted.extend(unique)
        nodes.append({"node": member["node"], "paused": bool(member["paused"]), "rejected": len(unique)})
    counted.sort(key=lambda item: (item["received_ms"], item["seq"]))
    return {"site": site, "distinct": len(counted), "nodes": nodes, "rejections": counted, "since": since}


def configure(db, now, slug, site, threshold, disposition):
    from . import channels
    channels.get(db, slug)
    if not isinstance(site, str) or not site:
        raise missing("站点")
    threshold = integer(threshold, 1, 1000, "独立拒绝阈值")
    if disposition not in ("expire", "revoke"):
        raise Rejected("invalid_disposition", "停发处置使用 expire 或 revoke")
    current = db.execute("SELECT * FROM site_policies WHERE slug = ? AND site = ?", (slug, site)).fetchone()
    if current is None:
        db.execute(
            "INSERT INTO site_policies(slug, site, threshold, disposition, enabled_ms) VALUES (?, ?, ?, ?, ?)",
            (slug, site, threshold, disposition, now),
        )
        events.record(db, slug, now, "site_policy_set", site=site, threshold=threshold, disposition=disposition)
    elif (current["threshold"], current["disposition"]) != (threshold, disposition):
        db.execute(
            "UPDATE site_policies SET threshold = ?, disposition = ? WHERE slug = ? AND site = ?",
            (threshold, disposition, slug, site),
        )
        events.record(db, slug, now, "site_policy_changed", site=site, threshold=threshold, disposition=disposition)
    # 策略可能在既有拒绝之后才启用：立即按当前证据复核一次。
    members = [dict(row, tags=json.loads(row["tags"]))
               for row in db.execute("SELECT * FROM subscribers WHERE slug = ?", (slug,))]
    member = next((item for item in members if item["tags"].get("site") == site), None)
    tripped = evaluate(db, now, slug, member) if member is not None else None
    return dict(policy(db, slug, site), triggered=tripped)


def _open_offers(db, slug, site):
    rows = db.execute(
        """SELECT o.seq, o.node, o.release, o.expires_ms FROM offers o
           JOIN subscribers u ON u.slug = o.slug AND u.node = o.node
           WHERE o.slug = ? AND o.state = 'open' AND o.candidate = 1 ORDER BY o.seq""",
        (slug,),
    ).fetchall()
    return [dict(row) for row in rows if json.loads(db.execute(
        "SELECT tags FROM subscribers WHERE slug = ? AND node = ?", (slug, row["node"])
    ).fetchone()["tags"]).get("site") == site]


def _trip(db, now, slug, site, setting, summary):
    block_id = db.execute(
        """INSERT INTO site_blocks(slug, site, threshold, disposition, triggered_ms, evidence)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (slug, site, setting["threshold"], setting["disposition"], now, json.dumps(summary["rejections"], ensure_ascii=False)),
    ).lastrowid
    offers = []
    for item in _open_offers(db, slug, site):
        if setting["disposition"] == "revoke":
            db.execute("UPDATE offers SET state = 'superseded' WHERE seq = ?", (item["seq"],))
            db.execute(
                "INSERT INTO site_block_offers(block, seq, disposition) VALUES (?, ?, 'revoked')",
                (block_id, item["seq"]),
            )
            events.record(db, slug, now, "site_offer_revoked", site=site, node=item["node"], seq=item["seq"], block=block_id)
            offers.append(dict(item, disposition="revoked"))
        else:
            db.execute(
                "INSERT INTO site_block_offers(block, seq, disposition) VALUES (?, ?, 'in_flight')",
                (block_id, item["seq"]),
            )
            offers.append(dict(item, disposition="in_flight"))
    events.record(
        db, slug, now, "site_blocked", site=site, block=block_id,
        threshold=setting["threshold"], disposition=setting["disposition"],
        distinct=summary["distinct"], evidence=[item["seq"] for item in summary["rejections"]],
        nodes=[item["node"] for item in summary["nodes"]], offers=[item["seq"] for item in offers],
    )
    return block_id, offers


def evaluate(db, now, slug, subscriber):
    """在拒绝落账后复核本站阈值，达到便停发并返回新增的停发记录。"""
    site = site_of(subscriber)
    if site is None or _block(db, slug, site) is not None:
        return None
    setting = db.execute("SELECT * FROM site_policies WHERE slug = ? AND site = ?", (slug, site)).fetchone()
    if setting is None:
        return None
    summary = evidence(db, slug, site, setting["enabled_ms"])
    if summary["distinct"] < setting["threshold"]:
        return None
    block_id, offers = _trip(db, now, slug, site, setting, summary)
    return {
        "id": block_id, "site": site, "threshold": setting["threshold"],
        "disposition": setting["disposition"], "tripped_now": True,
        "evidence": [item["seq"] for item in summary["rejections"]], "offers": offers,
    }


def current(db, slug, site):
    record = _block(db, slug, site)
    if record is None:
        return None
    setting = db.execute("SELECT * FROM site_policies WHERE slug = ? AND site = ?", (slug, site)).fetchone()
    offers = [dict(row) for row in db.execute(
        """SELECT b.seq, b.disposition, o.node, o.release, o.expires_ms, o.state
           FROM site_block_offers b JOIN offers o ON o.seq = b.seq WHERE b.block = ? ORDER BY b.seq""", (record["id"],),
    )]
    return dict(record, evidence=json.loads(record["evidence"]), offers=offers, configured=setting is not None)


def history(db, slug):
    rows = db.execute("SELECT * FROM site_blocks WHERE slug = ? ORDER BY id DESC", (slug,)).fetchall()
    return [dict(row, evidence=json.loads(row["evidence"])) for row in rows]


def release(db, now, slug, site):
    record = _block(db, slug, site)
    if record is None:
        raise conflict("site_not_blocked", "该站点未处于停发状态")
    db.execute("UPDATE site_blocks SET released_ms = ? WHERE id = ?", (now, record["id"]))
    # 解除停发同时重置证据基线，避免旧拒绝立刻再次触发同一停发。
    db.execute("UPDATE site_policies SET enabled_ms = ? WHERE slug = ? AND site = ?", (now, slug, site))
    events.record(db, slug, now, "site_block_released", site=site, block=record["id"])
    return dict(record, released_ms=now)
