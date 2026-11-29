from . import approvals, channels, cohorts, events, revisions, subscribers, targets
from .errors import conflict, missing
from .inputs import integer


def get(db, slug, number):
    row = db.execute("SELECT * FROM releases WHERE slug = ? AND id = ?", (slug, number)).fetchone()
    if row is None:
        raise missing("发布")
    return dict(row)


def listing(db, slug):
    return [dict(row) for row in db.execute("SELECT * FROM releases WHERE slug = ? ORDER BY id DESC", (slug,))]


def status(db, slug, number):
    release = get(db, slug, number)
    seats = cohorts.status(db, number)
    required = [seat for seat in seats if release["widened_ms"] is not None or seat["trial"]]
    blockers = [seat["node"] for seat in required if seat["applied_seq"] is None]
    seat_nodes = [seat["node"] for seat in seats]
    if release["stage"] == "trial":
        # 扩大后全部冻结席位都可领取，所以下一道批准门槛按整个冻结名单核对。
        gate_nodes, gate_label = seat_nodes, "扩大"
    elif release["stage"] in ("wide", "stable"):
        # 切稳后晚登记端也会改取新版本，按当前全部登记端核对。
        gate_nodes, gate_label = None, "切稳"
    else:
        gate_nodes, gate_label = None, "本轮"
    gate = approvals.review(db, slug, release["revision"], gate_nodes)
    seats_review = approvals.review(db, slug, release["revision"], seat_nodes)
    later = []
    if release["stage"] == "trial":
        # 冻结名单之外、切稳时才会纳入核对的区域单独提示。
        seat_labels = {scope["label"] for scope in seats_review["scopes"]}
        whole = approvals.review(db, slug, release["revision"], None)
        later = [scope["label"] for scope in whole["scopes"] if scope["label"] not in seat_labels]
    return dict(
        release, seats=seats, required=len(required), confirmed=len(required) - len(blockers),
        blockers=blockers,
        approvals={
            "gate": gate["gaps"], "ready": gate["ready"], "gate_label": gate_label,
            "scopes": gate["scopes"], "later": later,
        },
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
    endpoints = subscribers.list_subscribers(db, slug, active_only=True)
    number = db.execute("SELECT COALESCE(MAX(id), 0) + 1 FROM releases").fetchone()[0]
    trial = cohorts.selected(slug, number, fraction, endpoints)
    approved = approvals.require_ready(db, slug, revision, trial)
    approved_scopes = [scope["label"] for scope in approved["scopes"]]
    db.execute(
        "INSERT INTO releases(id, slug, revision, fraction, stage, started_ms) VALUES (?, ?, ?, ?, 'trial', ?)",
        (number, slug, revision, fraction, now),
    )
    count = cohorts.freeze(db, slug, number, fraction, endpoints)
    _invalidate_wrong_offers(db, slug)
    events.record(db, slug, now, "release_started", release=number, revision=revision, total=len(endpoints),
                  trial=count, approved=approved_scopes)
    return status(db, slug, number)


def advance(db, now, slug, number, action):
    current = status(db, slug, number)
    stage = current["stage"]
    if action == "withdraw" and stage in ("trial", "wide"):
        target = "withdrawn"
    elif (stage, action) in (("trial", "widen"), ("wide", "settle")):
        if current["blockers"]:
            raise conflict("receipts_pending", "待确认订阅端：" + "、".join(current["blockers"][:10]))
        missing = [gap["label"] for gap in current["approvals"]["gate"]]
        if missing:
            prefix = "扩大前仍有区域批准缺口：" if stage == "trial" else "切稳前仍有区域批准缺口："
            raise conflict("approvals_pending", prefix + "、".join(missing))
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
    return status(db, slug, number)
