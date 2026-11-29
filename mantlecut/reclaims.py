"""复领申请：在终局拒绝后由运维显式放开同一发布目标。

普通拉取（offers.pull）是代理侧网络重试：目标已有拒绝终局时只返回 idle。
复领是控制面的人工纠正入口：登记一条针对该端、该发布的申请，放开后代理
再次拉取会得到同一版本的新领取件（新序号、新有效期），旧拒绝件与回执仍
保留为证据。申请在发件前可撤回。
"""

from . import channels, events, rollout, subscribers, targets
from .errors import conflict, missing
from .inputs import short_text

MAX_OPERATOR = 120


def _channel(db, slug):
    return channels.get(db, slug)


def _subscriber(db, slug, node):
    return subscribers.get(db, slug, node)


def requested_for(db, slug, node, release):
    """该端、该发布当前是否存在待发件的复领申请。"""
    row = db.execute(
        "SELECT * FROM reclaims WHERE slug = ? AND node = ? AND release = ? AND status = 'requested'",
        (slug, node, release),
    ).fetchone()
    return dict(row) if row else None


def active_for(db, slug, node, release):
    """复领是否仍在等待该端给出新的终局回执。

    requested 状态尚未发件；issued 状态若复领新件已过期且没有任何终局回执，
    值班放开的意图仍然有效，普通重拉应继续补发同一目标。
    """
    pending = requested_for(db, slug, node, release)
    if pending:
        return pending
    row = db.execute(
        """SELECT rc.* FROM reclaims rc
           WHERE rc.slug = ? AND rc.node = ? AND rc.release = ? AND rc.status = 'issued'
             AND NOT EXISTS (
                 SELECT 1 FROM offers o JOIN receipts a ON a.seq = o.seq
                 WHERE o.slug = rc.slug AND o.node = rc.node AND o.seq >= rc.issued_seq
             )
           ORDER BY rc.id DESC LIMIT 1""",
        (slug, node, release),
    ).fetchone()
    return dict(row) if row else None


def request(db, now, slug, node, release, operator):
    _channel(db, slug)
    subscriber = _subscriber(db, slug, node)
    operator = short_text(operator, "操作人", MAX_OPERATOR)
    rollout.get(db, slug, release)
    target = targets.for_node(db, slug, node)
    if target is None or target["id"] != release:
        raise conflict("reclaim_target_changed", "该订阅端当前适用目标已改变，不能对旧发布申请复领")
    if requested_for(db, slug, node, release):
        raise conflict("reclaim_pending", "该订阅端已有待发件的复领申请，请勿重复提交")
    rejected = db.execute(
        """SELECT seq FROM offers WHERE slug = ? AND node = ? AND release = ? AND state = 'rejected'
           ORDER BY seq DESC LIMIT 1""",
        (slug, node, release),
    ).fetchone()
    if rejected is None:
        raise conflict("reclaim_without_rejection", "只有存在应用拒绝回执的目标才能申请复领")
    reclaim_id = db.execute(
        """INSERT INTO reclaims(slug, node, release, rejected_seq, requested_ms, requested_by, status)
           VALUES (?, ?, ?, ?, ?, ?, 'requested')""",
        (slug, node, release, rejected["seq"], now, operator),
    ).lastrowid
    events.record(
        db, slug, now, "reclaim_requested",
        node=node, release=release, reclaim=reclaim_id, rejected_seq=rejected["seq"], operator=operator,
    )
    return get(db, reclaim_id)


def cancel(db, now, slug, node, release, operator):
    _channel(db, slug)
    _subscriber(db, slug, node)
    operator = short_text(operator, "操作人", MAX_OPERATOR)
    pending = requested_for(db, slug, node, release)
    if pending is None:
        raise conflict("reclaim_not_pending", "没有待发件的复领申请可撤回")
    db.execute(
        "UPDATE reclaims SET status = 'cancelled', cancelled_ms = ? WHERE id = ?",
        (now, pending["id"]),
    )
    events.record(
        db, slug, now, "reclaim_cancelled",
        node=node, release=release, reclaim=pending["id"], operator=operator,
    )
    return get(db, pending["id"])


def mark_issued(db, now, slug, node, release, issued_seq):
    pending = requested_for(db, slug, node, release)
    if pending is None:
        return None
    db.execute(
        "UPDATE reclaims SET status = 'issued', issued_seq = ? WHERE id = ?",
        (issued_seq, pending["id"]),
    )
    events.record(
        db, slug, now, "reclaim_issued",
        node=node, release=release, reclaim=pending["id"],
        rejected_seq=pending["rejected_seq"], seq=issued_seq,
    )
    return get(db, pending["id"])


def get(db, reclaim_id):
    row = db.execute("SELECT * FROM reclaims WHERE id = ?", (reclaim_id,)).fetchone()
    if row is None:
        raise missing("复领申请")
    return dict(row)


def list_for_release(db, release):
    rows = db.execute(
        """SELECT rc.*, a.reason AS reject_reason, a.received_ms AS rejected_ms,
                  r.revision, ro.sha256 AS issued_sha256
           FROM reclaims rc
           JOIN offers ro ON ro.seq = rc.rejected_seq
           JOIN releases r ON r.id = rc.release
           LEFT JOIN receipts a ON a.seq = rc.rejected_seq
           WHERE rc.release = ? ORDER BY rc.id""",
        (release,),
    ).fetchall()
    return [dict(row) for row in rows]


def list_for_node(db, slug, node):
    rows = db.execute(
        """SELECT rc.*, a.reason AS reject_reason
           FROM reclaims rc LEFT JOIN receipts a ON a.seq = rc.rejected_seq
           WHERE rc.slug = ? AND rc.node = ? ORDER BY rc.id DESC LIMIT 40""",
        (slug, node),
    ).fetchall()
    return [dict(row) for row in rows]
