"""区域权属与可交接的放行决定。

每个订阅端归属一个区域，区域由受信运维组持有。运维组可以交班，历史持有记录保留。
放行决定属于某一轮的某个区域，由该区域当时的持有组记录，记录后不可改写。全局阶段推进
（扩大、切稳）必须为该轮所有必选席位所在区域取证，并把实际使用的决定快照写入证据表。
"""

import json

from . import channels, events
from .documents import canonical
from .errors import conflict
from .inputs import identifier, short_text

DECISIONS = ("cleared", "held")
REASONS = {
    "no_custodian": "尚无受信运维组",
    "pending": "尚未放行",
    "held": "运维组标记为未就绪",
}


def _row_to_view(row):
    return {
        "area": row["area"], "custody_id": row["custody_id"], "custodian": row["custodian"],
        "started_ms": row["started_ms"], "endpoints": row["endpoints"],
    }


def _area_rows(db, slug):
    return db.execute(
        """SELECT area, custody_id, custodian, started_ms, endpoints FROM (
             SELECT u.area AS area, c.id AS custody_id, c.custodian AS custodian,
                    c.started_ms AS started_ms,
                    (SELECT COUNT(*) FROM subscribers x WHERE x.slug = u.slug AND x.area = u.area) AS endpoints
             FROM (SELECT DISTINCT slug, area FROM subscribers WHERE slug = ?) u
             LEFT JOIN area_custody c ON c.slug = u.slug AND c.area = u.area AND c.ended_ms IS NULL
             UNION
             SELECT c.area, c.id, c.custodian, c.started_ms,
                    (SELECT COUNT(*) FROM subscribers x WHERE x.slug = c.slug AND x.area = c.area)
             FROM area_custody c WHERE c.slug = ? AND c.ended_ms IS NULL
           ) ORDER BY area""",
        (slug, slug),
    ).fetchall()


def current_custody(db, slug, area):
    row = db.execute(
        "SELECT * FROM area_custody WHERE slug = ? AND area = ? AND ended_ms IS NULL ORDER BY id DESC LIMIT 1",
        (slug, area),
    ).fetchone()
    return dict(row) if row else None


def listing(db, slug):
    channels.get(db, slug)
    return [_row_to_view(row) for row in _area_rows(db, slug)]


def list_custody_history(db, slug, area):
    channels.get(db, slug)
    return [dict(row) for row in db.execute(
        "SELECT * FROM area_custody WHERE slug = ? AND area = ? ORDER BY id", (slug, area),
    )]


def assign_custodian(db, now, slug, area, custodian, expected_custodian=None):
    """指派或交接区域持有组。expected_custodian 用于交班方确认自己仍是权属人。"""
    channels.get(db, slug)
    area = identifier(area, "区域")
    custodian = short_text(custodian, "受信运维组", 60)
    if expected_custodian is not None:
        expected_custodian = short_text(expected_custodian, "预期持有组", 60)
    current = current_custody(db, slug, area)
    if expected_custodian is not None and (current is None or current["custodian"] != expected_custodian):
        actual = current["custodian"] if current else None
        raise conflict("custody_changed", f"区域 {area} 当前由 {actual or '无人'} 持有，交班依据已过期")
    if current and current["custodian"] == custodian:
        return dict(next(view for view in map(_row_to_view, _area_rows(db, slug)) if view["area"] == area),
                    changed=False, previous=custodian)
    if current:
        db.execute("UPDATE area_custody SET ended_ms = ? WHERE id = ?", (now, current["id"]))
    custody_id = db.execute(
        "INSERT INTO area_custody(slug, area, custodian, started_ms) VALUES (?, ?, ?, ?)",
        (slug, area, custodian, now),
    ).lastrowid
    previous = current["custodian"] if current else None
    if previous:
        events.record(db, slug, now, "area_handover", area=area, previous=previous, custodian=custodian, custody=custody_id)
    else:
        events.record(db, slug, now, "area_custody_started", area=area, custodian=custodian, custody=custody_id)
    view = next(view for view in map(_row_to_view, _area_rows(db, slug)) if view["area"] == area)
    return dict(view, changed=True, previous=previous)


def latest_decision(db, release, area):
    row = db.execute(
        "SELECT * FROM clearance_decisions WHERE release = ? AND area = ? ORDER BY id DESC LIMIT 1",
        (release, area),
    ).fetchone()
    return dict(row) if row else None


def decisions(db, release):
    rows = db.execute(
        "SELECT * FROM clearance_decisions WHERE release = ? ORDER BY id", (release,),
    )
    return [dict(row) for row in rows]


def _area_in_release(db, release, area):
    return db.execute(
        "SELECT 1 FROM seats WHERE release = ? AND area = ? LIMIT 1",
        (release["id"], area),
    ).fetchone() is not None


def record_clearance(db, now, release, area, custodian, decision, note=None):
    """由区域当前持有组记录本轮该区域的放行结论。"""
    if decision not in DECISIONS:
        raise conflict("invalid_decision", "放行结论使用 cleared 或 held")
    if release["stage"] not in ("trial", "wide"):
        raise conflict("release_ended", "本轮已结束，不能再记录放行")
    area = identifier(area, "区域")
    custodian = short_text(custodian, "受信运维组", 60)
    note = None if note is None else short_text(note, "放行说明", 280)
    if not _area_in_release(db, release, area):
        raise conflict("area_not_in_release", f"区域 {area} 不在本轮席位中")
    custody = current_custody(db, release["slug"], area)
    if custody is None:
        raise conflict("area_unowned", f"区域 {area} 尚无受信运维组，无法放行")
    if custody["custodian"] != custodian:
        raise conflict("custodian_mismatch", f"区域 {area} 当前由 {custody['custodian']} 持有，{custodian} 不能代为放行")
    previous = latest_decision(db, release["id"], area)
    number = db.execute(
        """INSERT INTO clearance_decisions(release, area, custodian, decision, note, decided_ms, custody)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (release["id"], area, custodian, decision, note, now, custody["id"]),
    ).lastrowid
    events.record(db, release["slug"], now, "clearance_recorded", release=release["id"], area=area,
                  decision=decision, custodian=custodian, decision_id=number, custody=custody["id"])
    return {
        "id": number, "release": release["id"], "area": area, "custodian": custodian,
        "decision": decision, "note": note, "decided_ms": now, "custody": custody["id"],
        "previous_decision": previous["decision"] if previous else None,
    }


def gate(db, release, required_areas):
    """读取本轮必选区域的最新决定。只读，用于披露和推进前检查。"""
    result = []
    for area in sorted(required_areas):
        custody = current_custody(db, release["slug"], area)
        decision = latest_decision(db, release["id"], area)
        if decision is None:
            reason = "no_custodian" if custody is None else "pending"
        elif decision["decision"] == "held":
            reason = "held"
        else:
            reason = None
        result.append({
            "area": area,
            "custodian": custody["custodian"] if custody else None,
            "custody": custody["id"] if custody else None,
            "decision": decision["decision"] if decision else None,
            "decision_id": decision["id"] if decision else None,
            "decided_by": decision["custodian"] if decision else None,
            "decided_ms": decision["decided_ms"] if decision else None,
            "note": decision["note"] if decision else None,
            "carried_over": bool(decision and custody and decision["custodian"] != custody["custodian"]),
            "ok": reason is None,
            "reason": reason,
        })
    return result


def blockers(gate_rows):
    return [f"{row['area']}（{REASONS[row['reason']]}）" for row in gate_rows if row["reason"]]


def capture(db, now, release, from_stage, to_stage, gate_rows, seats):
    """把本次全局推进实际采用的区域决定和必选席位写成不可变证据。"""
    used = [{
        "area": row["area"], "decision_id": row["decision_id"], "decision": row["decision"],
        "custodian": row["decided_by"], "custody": row["custody"], "decided_ms": row["decided_ms"],
        "note": row["note"],
    } for row in gate_rows if row["ok"]]
    snapshot = [{
        "node": seat["node"], "rank": seat["rank"], "area": seat["area"], "applied_seq": seat["applied_seq"],
    } for seat in seats]
    number = db.execute(
        """INSERT INTO advance_evidence(release, from_stage, to_stage, decided_ms, areas, seats)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (release["id"], from_stage, to_stage, now, canonical(used), canonical(snapshot)),
    ).lastrowid
    return {"id": number, "release": release["id"], "from_stage": from_stage, "to_stage": to_stage,
            "decided_ms": now, "areas": used, "seats": snapshot}


def evidence(db, release):
    return [dict(row, areas=json.loads(row["areas"]), seats=json.loads(row["seats"])) for row in db.execute(
        "SELECT * FROM advance_evidence WHERE release = ? ORDER BY id", (release,),
    )]
