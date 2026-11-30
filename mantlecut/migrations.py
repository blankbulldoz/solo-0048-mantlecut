"""分批把代际 1 订阅端升级到代际 2，并在内容仍可被旧协议表达时退回。"""

from . import channels, events, subscribers, wire
from .errors import conflict, missing
from .inputs import integer, short_text
from .wire import digest


def _migration(db, slug, number):
    row = db.execute("SELECT * FROM migrations WHERE slug = ? AND id = ?", (slug, number)).fetchone()
    if row is None:
        raise missing("迁移")
    return dict(row)


def _open(db, slug, number):
    migration = _migration(db, slug, number)
    if migration["state"] != "open":
        raise conflict("migration_closed", "迁移已结束，不能继续分批操作")
    return migration


def _batch(db, migration, number):
    row = db.execute(
        "SELECT * FROM migration_batches WHERE migration = ? AND number = ?", (migration["id"], number)
    ).fetchone()
    if row is None:
        raise missing("迁移批次")
    return dict(row)


def _members(db, migration, batch=None):
    query = "SELECT * FROM migration_members WHERE migration = ?"
    args = [migration["id"]]
    if batch is not None:
        query += " AND batch = ?"
        args.append(batch["id"])
    query += " ORDER BY batch, node"
    return [dict(row) for row in db.execute(query, args)]


def list_migrations(db, slug):
    channels.get(db, slug)
    rows = db.execute("SELECT * FROM migrations WHERE slug = ? ORDER BY id DESC", (slug,))
    return [dict(row) for row in rows]


def _evidence(db, member):
    applied = db.execute(
        """SELECT o.seq, o.sha256, o.release, o.wire, o.legacy_ok, r.received_ms
           FROM offers o JOIN receipts r ON r.seq = o.seq
           WHERE o.slug = ? AND o.node = ? AND o.state = 'applied'
           ORDER BY o.seq DESC LIMIT 1""",
        (member["slug"], member["node"]),
    ).fetchone()
    if applied and applied["wire"] == 1:
        legacy_ok = wire.legacy_expressible(
            db.execute("SELECT payload FROM offers WHERE seq = ?", (applied["seq"],)).fetchone()["payload"]
        )
    else:
        legacy_ok = bool(applied and applied["legacy_ok"])
    baseline = db.execute(
        """SELECT o.seq, o.sha256, o.release, o.wire, o.legacy_ok, r.received_ms
           FROM offers o JOIN receipts r ON r.seq = o.seq
           WHERE o.slug = ? AND o.node = ? AND o.state = 'applied' AND o.wire = 1
           ORDER BY o.seq DESC LIMIT 1""",
        (member["slug"], member["node"]),
    ).fetchone()
    if baseline:
        baseline = dict(baseline)
        baseline["legacy_ok"] = wire.legacy_expressible(
            db.execute("SELECT payload FROM offers WHERE seq = ?", (baseline["seq"],)).fetchone()["payload"]
        )
    inflight = db.execute(
        "SELECT seq, sha256, release, wire FROM offers WHERE slug = ? AND node = ? AND state = 'open'",
        (member["slug"], member["node"]),
    ).fetchone()
    return (
        dict(applied, legacy_ok=legacy_ok) if applied else None,
        baseline if baseline else None,
        dict(inflight) if inflight else None,
    )


def _rollback_blocker(db, member):
    """返回该端不能直接退回代际 1 的原因；可退回时返回 None。"""
    applied, _, _ = _evidence(db, member)
    if applied and not applied["legacy_ok"]:
        return {
            "code": "v2_only_evidence",
            "message": f"端已应用代际 2 专有制品 #{applied['seq']}，退回旧代理将无法复现该有效配置",
        }
    endpoint = subscribers.get(db, member["slug"], member["node"])
    failure = subscribers.compatibility_failure(db, member["slug"], member["node"], endpoint["tags"], 1)
    if failure:
        return {"code": "legacy_incompatible", "message": failure}
    return None


def status(db, slug, number):
    migration = _migration(db, slug, number)
    batches = []
    blockers = []
    progress = {"total": 0, "upgraded": 0, "verified": 0, "rolled_back": 0}
    covered = set()
    for row in db.execute(
        "SELECT * FROM migration_batches WHERE migration = ? ORDER BY number", (migration["id"],)
    ):
        batch = dict(row)
        members = []
        for member in _members(db, migration, batch):
            applied, baseline, inflight = _evidence(db, member)
            current = subscribers.get(db, member["slug"], member["node"])
            member = dict(member, wire=current["wire"], applied=applied, baseline=baseline, inflight=inflight)
            member["paused"] = current["paused"]
            covered.add(member["node"])
            if current["wire"] == 2:
                if current["paused"]:
                    member["rollback_blocker"] = {"code": "paused_subscriber", "message": "端处于暂停，需恢复后再退回"}
                else:
                    member["rollback_blocker"] = _rollback_blocker(db, member)
            else:
                member["rollback_blocker"] = None
            members.append(member)
            progress["total"] += 1
            progress["upgraded"] += member["upgraded_ms"] is not None and member["rolled_back_ms"] is None
            progress["verified"] += member["verified_ms"] is not None and member["rolled_back_ms"] is None
            progress["rolled_back"] += member["rolled_back_ms"] is not None
            if member["rollback_blocker"]:
                blockers.append(dict(member["rollback_blocker"], node=member["node"], batch=batch["number"]))
        batches.append(dict(batch, members=members))
    remaining = [
        subscribers.public(item)
        for item in subscribers.list_subscribers(db, slug)
        if item["wire"] == 1 and item["node"] not in covered
    ]
    return dict(
        migration, batches=batches, progress=progress, remaining_legacy=remaining,
        fully_upgraded=progress["verified"] == progress["total"] and progress["total"] > 0,
        direct_rollback={"allowed": not blockers, "blockers": blockers},
    )


def create(db, now, slug, title, batch_size):
    channels.get(db, slug)
    title = short_text(title, "迁移标题", 80)
    batch_size = integer(batch_size, 1, 100, "每批端数")
    if db.execute("SELECT 1 FROM migrations WHERE slug = ? AND state = 'open'", (slug,)).fetchone():
        raise conflict("migration_in_progress", "该配置线已有进行中的迁移")
    channel = channels.get(db, slug)
    if channel["stable_release"] is None:
        raise conflict("no_stable_baseline", "迁移需先从现有稳态起步")
    legacy = [item for item in subscribers.list_subscribers(db, slug) if item["wire"] == 1 and not item["paused"]]
    if not legacy:
        raise conflict("nothing_to_migrate", "当前没有可取件的代际 1 订阅端")
    ranked = sorted(legacy, key=lambda item: (digest(f"{slug}/migration/{item['node']}".encode()), item["node"]))
    number = db.execute(
        "INSERT INTO migrations(slug, title, state, batch_size, base_release, created_ms) VALUES (?, ?, 'open', ?, ?, ?)",
        (slug, title, batch_size, channel["stable_release"], now),
    ).lastrowid
    inflight = []
    for position, endpoint in enumerate(ranked):
        batch_number = position // batch_size + 1
        row = db.execute(
            "SELECT id FROM migration_batches WHERE migration = ? AND number = ?", (number, batch_number)
        ).fetchone()
        if row is None:
            batch = db.execute(
                "INSERT INTO migration_batches(migration, number, planned_ms) VALUES (?, ?, ?)",
                (number, batch_number, now),
            ).lastrowid
        else:
            batch = row["id"]
        db.execute(
            "INSERT INTO migration_members(migration, batch, slug, node, wire_before, wire_after) VALUES (?, ?, ?, ?, 1, 2)",
            (number, batch, slug, endpoint["node"]),
        )
        pending = db.execute(
            "SELECT seq, sha256 FROM offers WHERE slug = ? AND node = ? AND state = 'open'", (slug, endpoint["node"])
        ).fetchone()
        if pending:
            inflight.append({"node": endpoint["node"], "seq": pending["seq"], "sha256": pending["sha256"], "wire": 1})
    events.record(
        db, slug, now, "migration_created", migration=number, batch_size=batch_size,
        base_release=channel["stable_release"], nodes=[item["node"] for item in ranked], inflight=inflight,
    )
    return status(db, slug, number)


def upgrade_batch(db, now, slug, number, batch_number):
    migration = _open(db, slug, number)
    batch = _batch(db, migration, integer(batch_number, 1, 2**63 - 1, "批次号"))
    if batch["rolled_back_ms"] is not None:
        raise conflict("batch_rolled_back", "该批次已退回，请新建迁移重新升级")
    if batch["upgraded_ms"] is not None:
        raise conflict("batch_upgraded", "该批次已升级")
    earlier = db.execute(
        """SELECT number FROM migration_batches WHERE migration = ? AND number < ?
           AND verified_ms IS NULL AND rolled_back_ms IS NULL ORDER BY number""",
        (migration["id"], batch["number"]),
    ).fetchall()
    if earlier:
        raise conflict("batch_order", "请先核验或退回较早批次：" + "、".join(str(row["number"]) for row in earlier))
    members = _members(db, migration, batch)
    upgraded = []
    for member in members:
        current = subscribers.get(db, slug, member["node"])
        if current["wire"] == 1:
            subscribers.change_wire(db, now, slug, member["node"], 2, actor=f"migration:{number}")
        db.execute("UPDATE migration_members SET upgraded_ms = ? WHERE migration = ? AND node = ?", (now, number, member["node"]))
        upgraded.append(member["node"])
    db.execute("UPDATE migration_batches SET upgraded_ms = ? WHERE id = ?", (now, batch["id"]))
    events.record(db, slug, now, "migration_batch_upgraded", migration=number, batch=batch["number"], nodes=upgraded)
    return status(db, slug, number)


def verify_batch(db, now, slug, number, batch_number):
    migration = _open(db, slug, number)
    batch = _batch(db, migration, integer(batch_number, 1, 2**63 - 1, "批次号"))
    if batch["rolled_back_ms"] is not None:
        raise conflict("batch_rolled_back", "该批次已退回")
    if batch["upgraded_ms"] is None:
        raise conflict("batch_not_upgraded", "请先升级该批次")
    if batch["verified_ms"] is not None:
        raise conflict("batch_verified", "该批次已核验")
    pending = []
    for member in _members(db, migration, batch):
        if member["rolled_back_ms"] is not None:
            continue
        applied, _, _ = _evidence(db, member)
        if applied is None or applied["wire"] != 2:
            pending.append(member["node"])
            continue
        issued = db.execute("SELECT issued_ms FROM offers WHERE seq = ?", (applied["seq"],)).fetchone()
        if issued["issued_ms"] < member["upgraded_ms"]:
            pending.append(member["node"])
    if pending:
        raise conflict("applications_pending", "等待代际 2 应用回执：" + "、".join(pending))
    db.execute("UPDATE migration_members SET verified_ms = ? WHERE batch = ? AND rolled_back_ms IS NULL", (now, batch["id"]))
    db.execute("UPDATE migration_batches SET verified_ms = ? WHERE id = ?", (now, batch["id"]))
    events.record(db, slug, now, "migration_batch_verified", migration=number, batch=batch["number"])
    return status(db, slug, number)


def _rolled_back_nodes(db, slug, migration_id):
    """本迁移期间曾被退回、且未重新升级的端；它们仍处代际 1，属于已接纳的最终状态。"""
    rows = db.execute(
        """SELECT node FROM migration_members WHERE migration = ? AND rolled_back_ms IS NOT NULL
           AND (upgraded_ms IS NULL OR upgraded_ms < rolled_back_ms)""",
        (migration_id,),
    )
    return {row["node"] for row in rows}


def complete(db, now, slug, number):
    migration = _open(db, slug, number)
    pending = [
        dict(row)["number"] for row in db.execute(
            "SELECT number FROM migration_batches WHERE migration = ? AND verified_ms IS NULL AND rolled_back_ms IS NULL ORDER BY number",
            (migration["id"],),
        )
    ]
    if pending:
        raise conflict("batches_pending", "尚有批次未核验：" + "、".join(str(item) for item in pending))
    rolled = _rolled_back_nodes(db, slug, number)
    remaining = [
        item["node"] for item in subscribers.list_subscribers(db, slug) if item["wire"] == 1 and item["node"] not in rolled
    ]
    if remaining:
        raise conflict("legacy_remaining", "仍有未纳入本轮迁移的代际 1 端：" + "、".join(remaining[:10]))
    db.execute("UPDATE migrations SET state = 'completed', completed_ms = ?, ended_ms = ? WHERE id = ?", (now, now, number))
    events.record(db, slug, now, "migration_completed", migration=number, retained_legacy=sorted(rolled))
    return status(db, slug, number)


def rollback(db, now, slug, number, batch_number=None):
    migration = _migration(db, slug, number)
    if migration["state"] not in ("open", "completed"):
        raise conflict("migration_closed", "迁移已结束，不能退回")
    args = [migration["id"]]
    query = "SELECT * FROM migration_members WHERE migration = ? AND wire_after = 2 AND rolled_back_ms IS NULL"
    if batch_number is not None:
        batch = _batch(db, migration, integer(batch_number, 1, 2**63 - 1, "批次号"))
        query += " AND batch = ?"
        args.append(batch["id"])
        if batch["rolled_back_ms"] is not None:
            raise conflict("batch_rolled_back", "该批次已退回")
    else:
        batch = None
    members = [dict(row) for row in db.execute(query + " ORDER BY batch, node", args)]
    if not members:
        raise conflict("nothing_to_rollback", "没有可退回的订阅端")
    blockers = []
    for member in members:
        if subscribers.get(db, slug, member["node"])["paused"]:
            blockers.append({"node": member["node"], "code": "paused_subscriber", "message": "端处于暂停，需先恢复再退回"})
            continue
        blocker = _rollback_blocker(db, member)
        if blocker:
            blockers.append(dict(blocker, node=member["node"]))
    if blockers:
        detail = "；".join(f"{item['node']}（{item['message']}）" for item in blockers[:5])
        raise conflict("rollback_blocked", "存在不能直接退回代际 1 的端：" + detail)
    reverted = []
    for member in members:
        subscribers.change_wire(db, now, slug, member["node"], 1, actor=f"migration:{number}")
        reverted.append(member["node"])
        db.execute(
            "UPDATE migration_members SET rolled_back_ms = ?, upgraded_ms = NULL, verified_ms = NULL WHERE migration = ? AND node = ?",
            (now, number, member["node"]),
        )
    if batch is not None:
        db.execute("UPDATE migration_batches SET rolled_back_ms = ?, upgraded_ms = NULL, verified_ms = NULL WHERE id = ?", (now, batch["id"]))
    else:
        for row in db.execute("SELECT id FROM migration_batches WHERE migration = ?", (number,)):
            db.execute(
                "UPDATE migration_batches SET rolled_back_ms = COALESCE(rolled_back_ms, ?) WHERE id = ?", (now, row["id"])
            )
        db.execute("UPDATE migrations SET state = 'rolled_back', ended_ms = ? WHERE id = ?", (now, number))
    events.record(
        db, slug, now, "migration_rolled_back", migration=number,
        batch=batch["number"] if batch else None, nodes=reverted,
    )
    return status(db, slug, number)
