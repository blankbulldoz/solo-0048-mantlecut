"""跨配置线联发：采集线与转发线同批改批，按端守住合法组合。

合法组合的关键次序是“先转发、后采集”：只有代理已经应用新的转发批量，
采集线才允许向它下发更大的发送批次。撤回回滚时次序相反，先收回采集。
"""

import json

from . import channels, cohorts, events, revisions, rollout, subscribers, targets
from .errors import conflict, missing
from .rules import resolve


def get(db, number):
    row = db.execute("SELECT * FROM joints WHERE id = ?", (number,)).fetchone()
    if row is None:
        raise missing("联发")
    return dict(row)


def list_joints(db):
    return [dict(row) for row in db.execute("SELECT * FROM joints ORDER BY id DESC")]


def active_joint(db):
    row = db.execute("SELECT * FROM joints WHERE stage = 'rolling' LIMIT 1").fetchone()
    return dict(row) if row else None


def rolling_for_channel(db, slug):
    row = db.execute(
        "SELECT * FROM joints WHERE stage = 'rolling' AND ? IN (collect_slug, forward_slug)",
        (slug,),
    ).fetchone()
    return dict(row) if row else None


def _node_tags(db, slug, node):
    row = db.execute("SELECT tags FROM subscribers WHERE slug = ? AND node = ?", (slug, node)).fetchone()
    if row is None:
        return None
    return json.loads(row["tags"])


def _effective_burst(db, slug, revision_id, node):
    revision = revisions.get(db, slug, revision_id)
    tags = _node_tags(db, slug, node)
    if tags is None:
        return None
    value, _ = resolve(revision["base"], revision["layers"], tags)
    return value["burst"]


def _check_audience(db, collect_slug, forward_slug, collect_revision, forward_revision):
    """每个登记在两条线上的同身份端，新采集批量不得超过新转发可接收批量。"""
    collect_nodes = {s["node"]: s for s in subscribers.list_subscribers(db, collect_slug)}
    forward_nodes = set(s["node"] for s in subscribers.list_subscribers(db, forward_slug))
    if not collect_nodes or not forward_nodes:
        raise conflict("joint_empty_audience", "两条配置线都需要已登记订阅端才能联发")
    failures = []
    for node in collect_nodes:
        if node not in forward_nodes:
            failures.append(f"订阅端 {node} 未登记在转发线 {forward_slug}")
            continue
        send_burst = _effective_burst(db, collect_slug, collect_revision, node)
        recv_burst = _effective_burst(db, forward_slug, forward_revision, node)
        if send_burst is not None and recv_burst is not None and send_burst > recv_burst:
            failures.append(f"订阅端 {node} 的采集批量 {send_burst} 超过转发批量 {recv_burst}")
    if failures:
        raise conflict("combination_illegal", "联发组合不合法：" + "；".join(failures))


def _start_one_release(db, now, slug, revision_id, joint_id):
    """复用单线发布的封存与席位冻结逻辑，并把发布挂到联发下。"""
    candidate = revisions.get(db, slug, revision_id)
    if candidate["signature"] is None:
        raise conflict("draft_not_sealed", "发布前请封存版本")
    if targets.active(db, slug):
        raise conflict("release_in_progress", f"配置线 {slug} 已有在途发布")
    report = revisions.preflight(db, candidate)
    if report["failures"]:
        first = report["failures"][0]
        raise conflict("audience_incompatible", f"{first['node'] or '基底'}无法使用该版本：{first['message']}")
    number = db.execute(
        """INSERT INTO releases(slug, revision, fraction, stage, started_ms, joint)
           VALUES (?, ?, 100, 'trial', ?, ?)""",
        (slug, revision_id, now, joint_id),
    ).lastrowid
    endpoints = subscribers.list_subscribers(db, slug, active_only=True)
    cohorts.freeze(db, slug, number, 100, endpoints)
    events.record(db, slug, now, "release_started", release=number, revision=revision_id,
                  total=len(endpoints), trial=len(endpoints), joint=joint_id)
    return number


def start(db, now, collect_slug, forward_slug, collect_revision, forward_revision):
    if collect_slug == forward_slug:
        raise conflict("joint_same_channel", "联发必须作用于两条不同配置线")
    channels.get(db, collect_slug)
    channels.get(db, forward_slug)
    if active_joint(db):
        raise conflict("joint_in_progress", "已有一轮在途联发，请先扩大切稳或撤回")
    for slug in (collect_slug, forward_slug):
        if targets.active(db, slug):
            raise conflict("release_in_progress", f"配置线 {slug} 已有在途发布")
    _check_audience(db, collect_slug, forward_slug, collect_revision, forward_revision)
    joint_id = db.execute(
        """INSERT INTO joints(collect_slug, forward_slug, collect_revision, forward_revision,
                              stage, started_ms)
           VALUES (?, ?, ?, ?, 'rolling', ?)""",
        (collect_slug, forward_slug, collect_revision, forward_revision, now),
    ).lastrowid
    # 先发转发，再发采集；采集线发布在 targets 侧仍受按端闸门约束。
    forward_release = _start_one_release(db, now, forward_slug, forward_revision, joint_id)
    collect_release = _start_one_release(db, now, collect_slug, collect_revision, joint_id)
    db.execute(
        "UPDATE joints SET collect_release = ?, forward_release = ? WHERE id = ?",
        (collect_release, forward_release, joint_id),
    )
    nodes = [s["node"] for s in subscribers.list_subscribers(db, collect_slug)]
    db.executemany(
        "INSERT INTO joint_gates(joint, node, collect_allowed) VALUES (?, ?, 0)",
        ((joint_id, node) for node in nodes),
    )
    rollout._invalidate_wrong_offers(db, collect_slug)
    rollout._invalidate_wrong_offers(db, forward_slug)
    events.record(db, collect_slug, now, "joint_started", joint=joint_id,
                  collect_revision=collect_revision, forward_revision=forward_revision,
                  forward_release=forward_release, collect_release=collect_release)
    return status(db, joint_id)


def _gate_open(db, joint, node):
    """转发线新发布已被该端成功应用，才打开采集闸门。"""
    row = db.execute(
        "SELECT 1 FROM offers WHERE slug = ? AND node = ? AND release = ? AND state = 'applied' LIMIT 1",
        (joint["forward_slug"], node, joint["forward_release"]),
    ).fetchone()
    return row is not None


def _refresh_gates(db, joint):
    for row in db.execute("SELECT node FROM joint_gates WHERE joint = ?", (joint["id"],)).fetchall():
        if _gate_open(db, joint, row["node"]):
            db.execute(
                "UPDATE joint_gates SET collect_allowed = 1 WHERE joint = ? AND node = ? AND collect_allowed = 0",
                (joint["id"], row["node"]),
            )


def note_receipt(db, slug, node):
    """转发线应用回执到达后，按需打开对应端的采集闸门。"""
    joint = rolling_for_channel(db, slug)
    if joint is None or slug != joint["forward_slug"]:
        return
    _refresh_gates(db, joint)


def resolve_collect_target(db, slug, node, base_target):
    """采集线目标在联发滚动期受按端闸门约束，未开门的端继续用上一个稳态。"""
    joint = rolling_for_channel(db, slug)
    if joint is None or slug != joint["collect_slug"]:
        return base_target
    gate = db.execute(
        "SELECT collect_allowed FROM joint_gates WHERE joint = ? AND node = ?",
        (joint["id"], node),
    ).fetchone()
    allowed = bool(gate and gate["collect_allowed"]) or _gate_open(db, joint, node)
    if allowed and base_target and base_target["id"] == joint["collect_release"]:
        return base_target
    stable = channels.get(db, slug)["stable_release"]
    if stable is None:
        return None
    return dict(db.execute("SELECT * FROM releases WHERE id = ?", (stable,)).fetchone())


def _applied_release(db, slug, node, release_id):
    return db.execute(
        "SELECT 1 FROM offers WHERE slug = ? AND node = ? AND release = ? AND state = 'applied' LIMIT 1",
        (slug, node, release_id),
    ).fetchone() is not None


def _gate_rows(db, joint):
    return db.execute(
        "SELECT node, collect_allowed FROM joint_gates WHERE joint = ? ORDER BY node",
        (joint["id"],),
    ).fetchall()


def status(db, number):
    joint = get(db, number)
    rows = _gate_rows(db, joint)
    nodes = []
    waiting_collect, waiting_forward, stuck_old = [], [], []
    for row in rows:
        node = row["node"]
        forward_applied = _applied_release(db, joint["forward_slug"], node, joint["forward_release"])
        collect_applied = _applied_release(db, joint["collect_slug"], node, joint["collect_release"])
        allowed = bool(row["collect_allowed"]) or forward_applied
        if forward_applied and collect_applied:
            combination = "new_new"
        elif forward_applied:
            combination = "new_old"
            waiting_collect.append(node)
        else:
            combination = "old_old"
            waiting_forward.append(node)
        if joint["stage"] == "withdrawn":
            # 撤回后新目标全部失效，端的期望组合回到旧稳态。
            combination = "rolled_back" if not (forward_applied and collect_applied) else "rollback_pending"
        elif not forward_applied:
            # 仍卡旧组合（旧转发 + 旧采集）只在联发进行中作为卡点暴露。
            stuck_old.append(node)
        nodes.append({
            "node": node,
            "forward_applied": forward_applied,
            "collect_applied": collect_applied,
            "collect_allowed": allowed,
            "combination": combination,
        })
    blockers = waiting_forward + waiting_collect if joint["stage"] == "rolling" else []
    result = dict(joint, seats=nodes, total=len(nodes),
                  confirmed=sum(1 for item in nodes if item["forward_applied"] and item["collect_applied"]),
                  waiting_forward=waiting_forward if joint["stage"] == "rolling" else [],
                  waiting_collect=waiting_collect if joint["stage"] == "rolling" else [],
                  stuck_old=stuck_old, blockers=blockers)
    return result


def _require_rolling(db, number):
    joint = get(db, number)
    if joint["stage"] != "rolling":
        raise conflict("joint_stage", "联发已结束，无法再推进或撤回")
    return joint


def widen(db, now, number):
    joint = _require_rolling(db, number)
    _refresh_gates(db, joint)
    current = status(db, number)
    if current["blockers"]:
        raise conflict("joint_receipts_pending", "联发门槛未满足，等待端：" + "、".join(current["blockers"][:10]))
    for slug, release_id in ((joint["forward_slug"], joint["forward_release"]),
                             (joint["collect_slug"], joint["collect_release"])):
        db.execute("UPDATE releases SET stage = 'wide', widened_ms = ? WHERE id = ?", (now, release_id))
        events.record(db, slug, now, "release_wide", release=release_id, confirmed=current["total"],
                      required=current["total"], joint=number)
    events.record(db, joint["collect_slug"], now, "joint_widened", joint=number)
    return status(db, number)


def settle(db, now, number):
    joint = _require_rolling(db, number)
    current = status(db, number)
    if current["blockers"]:
        raise conflict("joint_receipts_pending", "联发门槛未满足，等待端：" + "、".join(current["blockers"][:10]))
    # 先让转发线切稳，再切采集线，保证采集放大时转发已具备更大接收批量。
    for slug, release_id in ((joint["forward_slug"], joint["forward_release"]),
                             (joint["collect_slug"], joint["collect_release"])):
        db.execute(
            "UPDATE releases SET stage = 'stable', widened_ms = COALESCE(widened_ms, ?), ended_ms = ? WHERE id = ?",
            (now, now, release_id),
        )
        db.execute("UPDATE channels SET stable_release = ? WHERE slug = ?", (release_id, slug))
        events.record(db, slug, now, "release_stable", release=release_id, confirmed=current["total"],
                      required=current["total"], joint=number)
    db.execute("UPDATE joints SET stage = 'stable', ended_ms = ? WHERE id = ?", (now, number))
    events.record(db, joint["collect_slug"], now, "joint_settled", joint=number)
    return status(db, number)


def withdraw(db, now, number):
    joint = _require_rolling(db, number)
    # 回滚次序与下发相反：先撤回采集，再撤回转发，避免采集批量悬空。
    for slug, release_id in ((joint["collect_slug"], joint["collect_release"]),
                             (joint["forward_slug"], joint["forward_release"])):
        db.execute(
            "UPDATE releases SET stage = 'withdrawn', ended_ms = ? WHERE id = ?",
            (now, release_id),
        )
        events.record(db, slug, now, "release_withdrawn", release=release_id, joint=number)
    db.execute("UPDATE joints SET stage = 'withdrawn', ended_ms = ? WHERE id = ?", (now, number))
    rollout._invalidate_wrong_offers(db, joint["collect_slug"])
    rollout._invalidate_wrong_offers(db, joint["forward_slug"])
    events.record(db, joint["collect_slug"], now, "joint_withdrawn", joint=number)
    return status(db, number)
