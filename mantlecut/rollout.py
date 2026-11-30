from . import channels, cohorts, events, revisions, subscribers, targets
from .errors import conflict, missing
from .inputs import identifier, integer


def get(db, slug, number):
    row = db.execute("SELECT * FROM releases WHERE slug = ? AND id = ?", (slug, number)).fetchone()
    if row is None:
        raise missing("发布")
    return dict(row)


def listing(db, slug):
    return [dict(row) for row in db.execute("SELECT * FROM releases WHERE slug = ? ORDER BY id DESC", (slug,))]


def _current_step(db, number):
    row = db.execute("SELECT COALESCE(MAX(step), 0) AS step FROM widen_steps WHERE release = ?", (number,)).fetchone()
    return row["step"]


def status(db, slug, number):
    release = get(db, slug, number)
    seats = cohorts.status(db, number)
    step = _current_step(db, number)
    # 门槛只统计已经激活的席位：试发（第 0 步）及此前各扩大步纳入的端。
    required = [seat for seat in seats if seat["step"] is not None]
    blockers = [seat["node"] for seat in required if seat["applied_seq"] is None]
    ladder = cohorts.steps(db, number)
    waiting = [
        {
            "step": seat["step"],
            "site": seat["site"],
            "node": seat["node"],
            "rank": seat["rank"],
            "paused": seat["paused"],
            "latest": seat["latest"],
            "applied_seq": seat["applied_seq"],
        }
        for seat in seats
        if seat["step"] is None
    ]
    pending_sites = sorted({seat["site"] for seat in waiting if seat["site"] is not None})
    return dict(
        release,
        seats=seats,
        steps=ladder,
        current_step=step,
        required=len(required),
        confirmed=len(required) - len(blockers),
        blockers=blockers,
        pending=waiting,
        pending_sites=pending_sites,
        frozen_total=len(seats),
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
    return status(db, slug, number)


def widen(db, now, slug, number, site=None):
    """把冻结名单中的下一批席位纳入在途目标，可按站点重复执行。"""
    current = status(db, slug, number)
    if current["stage"] not in ("trial", "wide"):
        raise conflict("release_stage", "当前阶段无法执行扩大")
    step = current["current_step"]
    if site is not None:
        site = identifier(site, "站点")
    candidates = [seat for seat in current["seats"] if seat["step"] is None]
    if not candidates:
        # 全量试发时没有额外席位：记录一次空扩大以维持 trial->wide 的兼容语义。
        if site is not None:
            raise conflict("widen_complete", "冻结席位已全部纳入，没有可扩大的端")
        next_step = step + 1
        db.execute(
            "INSERT INTO widen_steps(release, step, site, created_ms) VALUES (?, ?, NULL, ?)",
            (number, next_step, now),
        )
        db.execute("UPDATE releases SET stage = 'wide', widened_ms = COALESCE(widened_ms, ?) WHERE id = ?", (now, number))
        events.record(db, slug, now, "release_widen_step", release=number, step=next_step,
                      site=None, added=[], added_count=0)
        return status(db, slug, number)
    if site is not None:
        chosen = [seat for seat in candidates if seat["site"] == site]
        if not chosen:
            known = "、".join(current["pending_sites"]) or "无剩余站点"
            raise conflict("unknown_widen_site", f"冻结名单中没有待扩大的站点 {site}，剩余站点：{known}")
    else:
        chosen = candidates
    if current["blockers"]:
        raise conflict("receipts_pending", "待确认订阅端：" + "、".join(current["blockers"][:10]))
    next_step = step + 1
    db.executemany(
        "UPDATE seats SET step = ? WHERE release = ? AND node = ?",
        ((next_step, number, seat["node"]) for seat in chosen),
    )
    db.execute(
        "INSERT INTO widen_steps(release, step, site, created_ms) VALUES (?, ?, ?, ?)",
        (number, next_step, site, now),
    )
    db.execute("UPDATE releases SET stage = 'wide', widened_ms = COALESCE(widened_ms, ?) WHERE id = ?", (now, number))
    _invalidate_wrong_offers(db, slug)
    events.record(
        db, slug, now, "release_widen_step",
        release=number, step=next_step, site=site,
        added=[seat["node"] for seat in chosen], added_count=len(chosen),
    )
    return status(db, slug, number)


def advance(db, now, slug, number, action, *, site=None):
    if action == "widen":
        return widen(db, now, slug, number, site)
    current = status(db, slug, number)
    stage = current["stage"]
    if action == "withdraw" and stage in ("trial", "wide"):
        target = "withdrawn"
    elif (stage, action) == ("wide", "settle"):
        if current["blockers"]:
            raise conflict("receipts_pending", "待确认订阅端：" + "、".join(current["blockers"][:10]))
        # 切稳必须覆盖冻结时的全部席位，晚登记端不在名单内也不参与门槛。
        uncovered = [seat["node"] for seat in current["seats"] if seat["step"] is None]
        if uncovered:
            raise conflict("widen_incomplete", "仍有冻结席位未纳入扩大：" + "、".join(uncovered[:10]))
        target = "stable"
    else:
        raise conflict("release_stage", "当前阶段无法执行该操作")
    ended = now if target in ("stable", "withdrawn") else None
    widened = now if target == "stable" and current["widened_ms"] is None else current["widened_ms"]
    db.execute(
        "UPDATE releases SET stage = ?, widened_ms = ?, ended_ms = ? WHERE id = ?",
        (target, widened, ended, number),
    )
    if target == "stable":
        db.execute("UPDATE channels SET stable_release = ? WHERE slug = ?", (number, slug))
    _invalidate_wrong_offers(db, slug)
    events.record(db, slug, now, f"release_{target}", release=number, confirmed=current["confirmed"], required=current["required"])
    return status(db, slug, number)
