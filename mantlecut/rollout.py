import json

from . import channels, cohorts, events, revisions, subscribers, targets, waivers
from .errors import conflict, missing
from .inputs import integer


def get(db, slug, number):
    row = db.execute("SELECT * FROM releases WHERE slug = ? AND id = ?", (slug, number)).fetchone()
    if row is None:
        raise missing("发布")
    return dict(row)


def listing(db, slug):
    return [dict(row) for row in db.execute("SELECT * FROM releases WHERE slug = ? ORDER BY id DESC", (slug,))]


def status(db, slug, number, now=None):
    release = get(db, slug, number)
    seats = cohorts.status(db, number)
    required = [seat for seat in seats if release["widened_ms"] is not None or seat["trial"]]
    blockers = [seat["node"] for seat in required if seat["applied_seq"] is None]
    result = dict(release, seats=seats, required=len(required), confirmed=len(required) - len(blockers), blockers=blockers)
    result["widen_pending"] = []
    result["waiver_nodes"] = []
    result["widen_blocked"] = list(blockers)
    result["widen_evidence"] = waivers.widen_evidence(db, number)
    if release["stage"] == "trial":
        missing_non_trial = [
            seat["node"] for seat in seats
            if not seat["trial"] and seat["applied_seq"] is None
        ]
        result["widen_pending"] = missing_non_trial
        usable = waivers.active_for(db, number, now, missing_non_trial) if now is not None else {}
        result["waiver_nodes"] = sorted(usable)
        result["widen_blocked"] = sorted(
            set(blockers) | {node for node in missing_non_trial if node not in usable}
        )
    return result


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
    return status(db, slug, number, now)


def _consume_waivers(db, now, slug, number, board):
    """扩大提交时锁定仍有效的授权；撤销或过期与扩大并发时，无效授权会让整笔扩大失败。"""
    nodes = board["widen_pending"]
    chosen = waivers.active_for(db, number, now, nodes)
    missing = [node for node in nodes if node not in chosen]
    if missing:
        raise conflict("waiver_unavailable", "维护授权已过期或被撤销，无法覆盖：" + "、".join(missing[:10]))
    evidence = []
    for node in nodes:
        waiver = chosen[node]
        db.execute("UPDATE waivers SET consumed_ms = ? WHERE id = ? AND consumed_ms IS NULL", (now, waiver["id"]))
        if db.execute("SELECT changes()").fetchone()[0] != 1:
            raise conflict("waiver_unavailable", f"订阅端 {node} 的授权已被其他操作使用")
        evidence.append({
            "node": node, "waiver": waiver["id"], "granted_by": waiver["granted_by"],
            "reason": waiver["reason"], "granted_ms": waiver["granted_ms"],
            "expires_ms": waiver["expires_ms"], "consumed_ms": now,
        })
    evidence.sort(key=lambda item: item["node"])
    db.execute(
        "INSERT INTO widenings(release, slug, widened_ms, evidence) VALUES (?, ?, ?, ?)",
        (number, slug, now, json.dumps(evidence, ensure_ascii=False, sort_keys=True)),
    )
    for item in evidence:
        events.record(
            db, slug, now, "waiver_consumed",
            release=number, waiver=item["waiver"], node=item["node"], granted_by=item["granted_by"],
        )
    return evidence


def advance(db, now, slug, number, action):
    current = status(db, slug, number, now)
    stage = current["stage"]
    evidence = None
    if action == "withdraw" and stage in ("trial", "wide"):
        target = "withdrawn"
    elif (stage, action) in (("trial", "widen"), ("wide", "settle")):
        if action == "widen":
            # 试发关键席位必须有真实回执；维护端缺席只能由仍然有效的授权放行。
            if current["blockers"]:
                raise conflict("receipts_pending", "待确认试发席位：" + "、".join(current["blockers"][:10]))
            evidence = _consume_waivers(db, now, slug, number, current)
        else:
            # 切稳只认真实应用回执，维护授权不能代替最终确认。
            if current["blockers"]:
                raise conflict("receipts_pending", "待确认订阅端：" + "、".join(current["blockers"][:10]))
            evidence = None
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
    detail = dict(release=number, confirmed=current["confirmed"], required=current["required"])
    if evidence is not None:
        detail["waivers"] = [item["node"] for item in evidence]
    events.record(db, slug, now, f"release_{target}", **detail)
    return status(db, slug, number, now)
