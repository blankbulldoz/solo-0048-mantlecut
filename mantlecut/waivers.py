import json

from . import events, rollout
from .errors import conflict, missing
from .inputs import integer, short_text


def get(db, release, waiver_id):
    row = db.execute("SELECT * FROM waivers WHERE release = ? AND id = ?", (release, waiver_id)).fetchone()
    if row is None:
        raise missing("维护授权")
    return dict(row)


def derived_state(row, stage, now):
    """授权的有效状态：撤销与消费是持久事实，过期按当前时刻推导，发布扩大后未用授权关闭。"""
    if row["consumed_ms"] is not None:
        return "consumed"
    if row["revoked_ms"] is not None:
        return "revoked"
    if row["expires_ms"] is not None and row["expires_ms"] <= now:
        return "expired"
    if stage != "trial":
        return "closed"
    return "active"


def list_waivers(db, slug, release, now):
    current = rollout.get(db, slug, release)
    rows = db.execute("SELECT * FROM waivers WHERE release = ? ORDER BY id", (release,)).fetchall()
    result = []
    for row in rows:
        item = dict(row)
        item["state"] = derived_state(item, current["stage"], now)
        result.append(item)
    return result


def grant(db, now, slug, release, node, granted_by, reason, expires_ms):
    current = rollout.get(db, slug, release)
    if current["stage"] != "trial":
        raise conflict("release_stage", "仅试发阶段可以登记维护授权")
    seat = db.execute(
        "SELECT trial FROM seats WHERE release = ? AND slug = ? AND node = ?",
        (release, slug, node),
    ).fetchone()
    if seat is None:
        raise conflict("not_a_seat", "该订阅端不在本轮冻结席位中")
    if seat["trial"]:
        raise conflict("waiver_trial_seat", "试发席位必须提交应用回执，不能用维护授权代替")
    granted_by = short_text(granted_by, "授权人", 80)
    reason = short_text(reason, "维护原因", 280)
    if expires_ms is not None:
        expires_ms = integer(expires_ms, now + 1, 2**63 - 1, "授权过期时刻")
    waiver_id = db.execute(
        """INSERT INTO waivers(release, slug, node, granted_by, reason, granted_ms, expires_ms)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (release, slug, node, granted_by, reason, now, expires_ms),
    ).lastrowid
    events.record(
        db, slug, now, "waiver_granted",
        release=release, waiver=waiver_id, node=node, granted_by=granted_by,
        reason=reason, expires_ms=expires_ms,
    )
    return get(db, release, waiver_id) | {"state": "active"}


def revoke(db, now, slug, release, waiver_id, reason):
    current = rollout.get(db, slug, release)
    waiver = get(db, release, waiver_id)
    state = derived_state(waiver, current["stage"], now)
    if state != "active":
        raise conflict("waiver_not_active", f"授权当前为「{state}」状态，无法撤销")
    reason = short_text(reason, "撤销原因", 280)
    db.execute(
        "UPDATE waivers SET revoked_ms = ?, revoke_reason = ? WHERE id = ?",
        (now, reason, waiver_id),
    )
    events.record(
        db, slug, now, "waiver_revoked",
        release=release, waiver=waiver_id, node=waiver["node"], reason=reason,
    )
    return get(db, release, waiver_id) | {"state": "revoked"}


def active_for(db, release, now, nodes):
    """返回指定席位中当前仍有效的授权，每个端取最新一条。"""
    if not nodes:
        return {}
    placeholders = ",".join("?" for _ in nodes)
    rows = db.execute(
        f"""SELECT * FROM waivers WHERE release = ? AND node IN ({placeholders})
            AND revoked_ms IS NULL AND consumed_ms IS NULL
            AND (expires_ms IS NULL OR expires_ms > ?) ORDER BY id DESC""",
        (release, *nodes, now),
    ).fetchall()
    chosen = {}
    for row in rows:
        chosen.setdefault(row["node"], dict(row))
    return chosen


def widen_evidence(db, release):
    row = db.execute("SELECT evidence FROM widenings WHERE release = ?", (release,)).fetchone()
    return None if row is None else json.loads(row["evidence"])
