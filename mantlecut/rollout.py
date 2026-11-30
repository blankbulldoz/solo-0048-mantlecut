from . import channels, cohorts, events, revisions, subscribers, targets
from .errors import conflict, missing
from .inputs import integer


def get(db, slug, number):
    row = db.execute("SELECT * FROM releases WHERE slug = ? AND id = ?", (slug, number)).fetchone()
    if row is None:
        raise missing("发布")
    return dict(row)


def listing(db, slug):
    return [dict(row) for row in db.execute("SELECT * FROM releases WHERE slug = ? ORDER BY id DESC", (slug,))]


def status(db, now, slug, number):
    release = get(db, slug, number)
    seats = cohorts.status(db, number, now)
    required = [seat for seat in seats if release["widened_ms"] is not None or seat["trial"]]
    missing_receipts = [seat["node"] for seat in required if seat["applied_seq"] is None]
    stale = [seat["node"] for seat in required if seat["applied_seq"] is not None and not seat["evidence_fresh"]]
    blockers = missing_receipts + stale
    return dict(
        release, seats=seats, required=len(required),
        confirmed=len(required) - len(blockers),
        blockers=blockers, missing=missing_receipts, stale=stale,
        evidence_ttl_ms=release["evidence_ttl_ms"],
    )


def _invalidate_wrong_offers(db, slug):
    for row in db.execute("SELECT seq, node, release FROM offers WHERE slug = ? AND state = 'open'", (slug,)).fetchall():
        desired = targets.for_node(db, slug, row["node"])
        if desired is None or row["release"] != desired["id"]:
            db.execute("UPDATE offers SET state = 'superseded' WHERE seq = ?", (row["seq"],))


def start(db, now, slug, revision, fraction):
    channels.get(db, slug)
    integer(revision, 1, 2**63 - 1, "版本号")
    fraction = integer(fraction, 1, 100, "试发百分比")
    if targets.active(db, slug):
        raise conflict("release_in_progress", "该配置线已有在途发布")
    candidate = revisions.get(db, slug, revision)
    if candidate["signature"] is None:
        raise conflict("draft_not_sealed", "发布前请封存版本")
    report = revisions.preflight(db, candidate)
    if report["failures"]:
        first = report["failures"][0]
        raise conflict("audience_incompatible", f"{first['node'] or '基底'}无法使用该版本：{first['message']}")
    number = db.execute(
        "INSERT INTO releases(slug, revision, fraction, stage, started_ms) VALUES (?, ?, ?, 'trial', ?)",
        (slug, revision, fraction, now),
    ).lastrowid
    endpoints = subscribers.list_subscribers(db, slug, active_only=True)
    count = cohorts.freeze(db, slug, number, fraction, endpoints)
    _invalidate_wrong_offers(db, slug)
    events.record(db, slug, now, "release_started", release=number, revision=revision, total=len(endpoints), trial=count)
    return status(db, now, slug, number)


def configure_evidence_window(db, now, slug, number, ttl_ms):
    current = get(db, slug, number)
    if current["stage"] not in ("trial", "wide"):
        raise conflict("release_stage", "发布已结束，不能再配置证据窗口")
    ttl_ms = integer(ttl_ms, 1, 2**63 - 1, "证据有效窗口")
    db.execute("UPDATE releases SET evidence_ttl_ms = ? WHERE id = ?", (ttl_ms, number))
    events.record(db, slug, now, "evidence_window_configured", release=number, evidence_ttl_ms=ttl_ms)
    return status(db, now, slug, number)


def advance(db, now, slug, number, action, evidence_ttl_ms=None):
    if action == "settle" and evidence_ttl_ms is not None:
        configure_evidence_window(db, now, slug, number, evidence_ttl_ms)
    current = status(db, now, slug, number)
    stage = current["stage"]
    if action == "withdraw" and stage in ("trial", "wide"):
        target = "withdrawn"
    elif (stage, action) in (("trial", "widen"), ("wide", "settle")):
        if current["blockers"]:
            if current["stale"] and not current["missing"]:
                raise conflict("evidence_stale", "证据已超出有效窗口，需重新确认：" + "、".join(current["stale"][:10]))
            parts = []
            if current["missing"]:
                parts.append("待确认订阅端：" + "、".join(current["missing"][:10]))
            if current["stale"]:
                parts.append("证据超出有效窗口：" + "、".join(current["stale"][:10]))
            raise conflict("receipts_pending", "；".join(parts))
        target = "wide" if stage == "trial" else "stable"
    else:
        raise conflict("release_stage", "当前阶段无法执行该操作")
    ended = now if target in ("stable", "withdrawn") else None
    widened = now if target == "wide" else current["widened_ms"]
    db.execute(
        "UPDATE releases SET stage = ?, widened_ms = ?, ended_ms = ? WHERE id = ?",
        (target, widened, ended, number),
    )
    if target == "stable":
        db.execute("UPDATE channels SET stable_release = ? WHERE slug = ?", (number, slug))
    _invalidate_wrong_offers(db, slug)
    events.record(db, slug, now, f"release_{target}", release=number, confirmed=current["confirmed"], required=current["required"])
    return status(db, now, slug, number)
