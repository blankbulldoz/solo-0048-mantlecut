import json

from . import channels, cohorts, coverage, events, revisions, subscribers, targets
from .documents import canonical
from .errors import conflict, missing
from .inputs import integer


def get(db, slug, number):
    row = db.execute("SELECT * FROM releases WHERE slug = ? AND id = ?", (slug, number)).fetchone()
    if row is None:
        raise missing("发布")
    return dict(row, coverage=json.loads(row["coverage"]))


def listing(db, slug):
    return [get(db, slug, row["id"]) for row in db.execute(
        "SELECT id FROM releases WHERE slug = ? ORDER BY id DESC", (slug,))]


def status(db, slug, number):
    release = get(db, slug, number)
    seats = cohorts.status(db, number)
    for seat in seats:
        seat["coverage"] = coverage.explain(release["coverage"], seat)
    required = [seat for seat in seats if release["widened_ms"] is not None or seat["trial"]]
    blockers = [seat["node"] for seat in required if seat["applied_seq"] is None]
    return dict(release, seats=seats, required=len(required), confirmed=len(required) - len(blockers), blockers=blockers)


def _invalidate_wrong_offers(db, slug):
    for row in db.execute("SELECT seq, node, release FROM offers WHERE slug = ? AND state = 'open'", (slug,)).fetchall():
        desired = targets.for_node(db, slug, row["node"])
        if desired is None or row["release"] != desired["id"]:
            db.execute("UPDATE offers SET state = 'superseded' WHERE seq = ?", (row["seq"],))


def _next_release_id(db):
    row = db.execute("SELECT COALESCE(MAX(id), 0) + 1 AS next_id FROM releases").fetchone()
    return row["next_id"]


def _prepare(db, slug, revision, fraction, requirements):
    channels.get(db, slug)
    integer(revision, 1, 2**63 - 1, "版本号")
    fraction = integer(fraction, 1, 100, "试发百分比")
    requirements = coverage.normalize(requirements)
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
    projected = _next_release_id(db)
    plan = cohorts.plan(slug, projected, fraction, endpoints, requirements)
    return candidate, plan, requirements


def preview(db, slug, revision, fraction, requirements):
    """不落库的试发预看：席位、覆盖命中与预算冲突都在启动前可见。"""
    _, plan, requirements = _prepare(db, slug, revision, fraction, requirements)
    trial_nodes = set(plan["trial_nodes"])
    roster = [
        {
            "node": endpoint["node"], "rank": rank, "wire": endpoint["wire"],
            "tags": endpoint["tags"], "trial": endpoint["node"] in trial_nodes,
            "coverage": coverage.explain(requirements, endpoint),
        }
        for rank, endpoint in enumerate(plan["ranked"], 1)
    ]
    return {
        "projected_release": _next_release_id(db), "revision": revision, "fraction": fraction,
        "coverage": requirements, "total": len(plan["ranked"]), "budget": plan["budget"],
        "required": plan["required"], "roster": roster,
    }


def start(db, now, slug, revision, fraction, requirements=None):
    _, plan, requirements = _prepare(db, slug, revision, fraction, requirements)
    projected = _next_release_id(db)
    number = db.execute(
        "INSERT INTO releases(slug, revision, fraction, coverage, stage, started_ms) VALUES (?, ?, ?, ?, 'trial', ?)",
        (slug, revision, fraction, canonical(requirements), now),
    ).lastrowid
    if number != projected:
        raise conflict("release_concurrency", "发布编号与预看结果不一致，请重新预看")
    count = cohorts.freeze(db, slug, number, plan)
    _invalidate_wrong_offers(db, slug)
    events.record(
        db, slug, now, "release_started", release=number, revision=revision,
        total=len(plan["ranked"]), trial=count, coverage=requirements,
    )
    return status(db, slug, number)


def advance(db, now, slug, number, action):
    current = status(db, slug, number)
    stage = current["stage"]
    if action == "withdraw" and stage in ("trial", "wide"):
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
    return status(db, slug, number)
