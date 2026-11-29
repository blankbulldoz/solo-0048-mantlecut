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


def is_scheduled(release, now):
    """预约发布在服务端时钟到达激活点前都不允许应用。"""
    return release["stage"] == "scheduled" and (release["activate_at_ms"] is None or now < release["activate_at_ms"])


def status(db, slug, number, now=None):
    release = get(db, slug, number)
    seats = cohorts.status(db, number)
    scheduled = is_scheduled(release, now) if now is not None else release["stage"] == "scheduled"
    # 预约未激活或已撤回的发布不形成灰度门槛：没有任何回执会被计入。
    gated = not scheduled and release["stage"] != "withdrawn"
    missed_set = cohorts.missed_nodes(db, number)
    if gated:
        if release["widened_ms"] is None:
            # 试发门槛：漏窗端本阶段无法确认，留待扩大后补应用，不阻塞扩大决策。
            required = [seat for seat in seats if seat["trial"] and seat["node"] not in missed_set]
        else:
            # 全量门槛：扩大后漏窗端重新适用，全部冻结席位都须确认。
            required = list(seats)
    else:
        required = []
    blockers = [seat["node"] for seat in required if seat["applied_seq"] is None]
    staged = [seat["node"] for seat in seats if seat["latest"] == "open"]
    delivered = [seat["node"] for seat in seats if seat["latest"] is not None]
    applied = [seat["node"] for seat in seats if seat["applied_seq"] is not None]
    missed = [seat["node"] for seat in seats if seat["missed"]]
    return dict(
        release, scheduled=scheduled, seats=seats, required=len(required),
        confirmed=len(required) - len(blockers), blockers=blockers,
        staged_nodes=staged, delivered_nodes=delivered, applied_nodes=applied, missed_nodes=missed,
    )


def activation_due(db, slug, now):
    row = db.execute(
        "SELECT * FROM releases WHERE slug = ? AND stage = 'scheduled' AND activate_at_ms IS NOT NULL AND activate_at_ms <= ?",
        (slug, now),
    ).fetchone()
    return dict(row) if row else None


def _activate(db, now, release):
    """把预约发布切到试发，仅由持久写事务调用。"""
    number = release["id"]
    db.execute("UPDATE releases SET stage = 'trial', activated_ms = ? WHERE id = ?", (now, number))
    events.record(db, release["slug"], now, "release_activated", release=number, activate_at=release["activate_at_ms"])
    return status(db, release["slug"], number, now)


def activate_due(db, now, slug):
    """代理交互路径上的惰性激活：到点的预约发布在此刻才进入试发。"""
    due = activation_due(db, slug, now)
    return _activate(db, now, due) if due else None


def activate(db, now, slug, number):
    """运维显式激活，可在预约点之前手动开闸。"""
    release = get(db, slug, number)
    if release["stage"] != "scheduled":
        raise conflict("release_stage", "发布不在预约待激活阶段")
    return _activate(db, now, release)


def _invalidate_wrong_offers(db, slug):
    for row in db.execute("SELECT seq, node, release FROM offers WHERE slug = ? AND state = 'open'", (slug,)).fetchall():
        desired = targets.for_node(db, slug, row["node"])
        if desired is None or row["release"] != desired["id"]:
            db.execute("UPDATE offers SET state = 'superseded' WHERE seq = ?", (row["seq"],))


def start(db, now, slug, revision, fraction, activate_at=None):
    channels.get(db, slug)
    integer(revision, 1, 2**63 - 1, "版本号")
    fraction = integer(fraction, 1, 100, "试发百分比")
    if activate_at is not None:
        integer(activate_at, 1, 2**63 - 1, "预约激活时刻")
        if activate_at <= now:
            raise conflict("activation_in_past", "预约激活时刻必须晚于当前服务端时间")
    if targets.active(db, slug):
        raise conflict("release_in_progress", "该配置线已有在途发布")
    candidate = revisions.get(db, slug, revision)
    if candidate["signature"] is None:
        raise conflict("draft_not_sealed", "发布前请封存版本")
    report = revisions.preflight(db, candidate)
    if report["failures"]:
        first = report["failures"][0]
        raise conflict("audience_incompatible", f"{first['node'] or '基底'}无法使用该版本：{first['message']}")
    stage = "scheduled" if activate_at is not None else "trial"
    number = db.execute(
        "INSERT INTO releases(slug, revision, fraction, stage, started_ms, activate_at_ms) VALUES (?, ?, ?, ?, ?, ?)",
        (slug, revision, fraction, stage, now, activate_at),
    ).lastrowid
    endpoints = subscribers.list_subscribers(db, slug, active_only=True)
    count = cohorts.freeze(db, slug, number, fraction, endpoints)
    _invalidate_wrong_offers(db, slug)
    events.record(
        db, slug, now, "release_started", release=number, revision=revision,
        total=len(endpoints), trial=count, activate_at=activate_at,
    )
    return status(db, slug, number, now)


def advance(db, now, slug, number, action):
    if action == "activate":
        return activate(db, now, slug, number)
    current = status(db, slug, number, now)
    stage = current["stage"]
    if action == "withdraw" and stage in ("scheduled", "trial", "wide"):
        target = "withdrawn"
    elif (stage, action) in (("trial", "widen"), ("wide", "settle")):
        if current["blockers"]:
            raise conflict("receipts_pending", "待确认订阅端：" + "、".join(current["blockers"][:10]))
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
    return status(db, slug, number, now)
