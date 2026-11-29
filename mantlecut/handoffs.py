"""旧上游退役交接：逐端迁移证据、保留路径判断和结案。

交接在一次配置变更前开立，记录旧、新两个逻辑上游。评估时按每个订阅端
当前适用发布合成出的有效 ``upstream``，以及该端最后一笔成功应用回执里
制品字节携带的 ``upstream``，判断它实际仍在走向哪条收集路径。只有当前
目标已经指向新上游、该目标上的应用回执已签收、没有在途发布，全部端都
满足时才给出可退役结论；否则结论明确要求保留旧路径（必要时新旧都保留）。
"""

import json

from . import channels, events, revisions, rules, subscribers, targets
from .documents import canonical
from .errors import Rejected, conflict, missing
from .inputs import identifier


def get(db, slug, number):
    row = db.execute("SELECT * FROM upstream_handoffs WHERE slug = ? AND id = ?", (slug, number)).fetchone()
    if row is None:
        raise missing("上游交接")
    return dict(row)


def listing(db, slug):
    return [dict(row) for row in db.execute(
        "SELECT * FROM upstream_handoffs WHERE slug = ? ORDER BY id DESC", (slug,)
    )]


def _payload_upstream(payload):
    try:
        value = json.loads(payload)
    except (ValueError, TypeError):
        return None
    return value.get("upstream") if isinstance(value, dict) else None


def _known_upstreams(db, slug):
    names = set()
    for row in db.execute("SELECT base, layers FROM revisions WHERE slug = ?", (slug,)):
        names.add(json.loads(row["base"]).get("upstream"))
        for layer in json.loads(row["layers"]):
            if "upstream" in layer["patch"]:
                names.add(layer["patch"]["upstream"])
    names.discard(None)
    return names


def open_handoff(db, now, slug, old_upstream, new_upstream):
    channels.get(db, slug)
    old_upstream = identifier(old_upstream, "旧上游")
    new_upstream = identifier(new_upstream, "新上游")
    if old_upstream == new_upstream:
        raise Rejected("same_upstream", "新旧上游必须使用不同名称")
    if db.execute("SELECT 1 FROM upstream_handoffs WHERE slug = ? AND outcome IS NULL", (slug,)).fetchone():
        raise conflict("handoff_in_progress", "该配置线已有未结案的上游交接")
    if channels.get(db, slug)["stable_release"] is None:
        raise conflict("no_stable", "先切出稳态，再确认要交接的旧上游")
    if old_upstream not in _known_upstreams(db, slug):
        raise Rejected("unknown_old_upstream", f"配置线从未使用过上游 {old_upstream}")
    number = db.execute(
        "INSERT INTO upstream_handoffs(slug, old_upstream, new_upstream, opened_ms) VALUES (?, ?, ?, ?)",
        (slug, old_upstream, new_upstream, now),
    ).lastrowid
    events.record(db, slug, now, "handoff_opened", handoff=number, old=old_upstream, new=new_upstream)
    return report(db, slug, number)


def _node(db, slug, subscriber, old, new):
    target = targets.for_node(db, slug, subscriber["node"])
    record = {
        "node": subscriber["node"], "wire": subscriber["wire"], "paused": subscriber["paused"],
        "target_release": target["id"] if target else None,
        "target_revision": target["revision"] if target else None,
        "target_upstream": None, "target_base_upstream": None, "matched": [], "pinning": [],
        "applied_seq": None, "applied_release": None, "applied_upstream": None,
        "applied_current_seq": None, "applied_current_upstream": None,
        "open_seq": None, "open_release": None,
        "status": None, "reason": None,
    }
    if target:
        revision = revisions.get(db, slug, target["revision"])
        value, matched = rules.resolve(revision["base"], revision["layers"], subscriber["tags"])
        record.update(
            target_upstream=value["upstream"], target_base_upstream=revision["base"].get("upstream"),
            matched=matched,
            pinning=[layer["id"] for layer in revision["layers"]
                     if layer["id"] in matched and "upstream" in layer["patch"]],
        )

    applied = db.execute(
        """SELECT o.seq, o.release, o.payload FROM offers o JOIN receipts a ON a.seq = o.seq
           WHERE o.slug = ? AND o.node = ? AND o.state = 'applied' ORDER BY o.seq DESC LIMIT 1""",
        (slug, subscriber["node"]),
    ).fetchone()
    if applied:
        record.update(applied_seq=applied["seq"], applied_release=applied["release"],
                      applied_upstream=_payload_upstream(applied["payload"]))
        if target and applied["release"] == target["id"]:
            record.update(applied_current_seq=applied["seq"], applied_current_upstream=record["applied_upstream"])

    opened = db.execute(
        """SELECT seq, release FROM offers WHERE slug = ? AND node = ? AND state = 'open'
           ORDER BY seq DESC LIMIT 1""",
        (slug, subscriber["node"]),
    ).fetchone()
    if opened:
        record.update(open_seq=opened["seq"], open_release=opened["release"])

    record["reverted"] = bool(
        record["applied_upstream"] == new and target and record["applied_release"] != target["id"]
    )
    record["status"], record["reason"] = _verdict(record, old, new)
    return record


def _verdict(record, old, new):
    note = "；曾在撤回的候选发布上应用新上游，须重领稳态核对" if record["reverted"] else ""
    if record["paused"]:
        return "offline", "已暂停取件，沿用最后一笔应用证据"
    if record["target_upstream"] is None:
        return "no_target", "没有适用的稳态或在途发布"
    if record["target_upstream"] == old:
        if record["pinning"]:
            return "holds_old", "叠层 " + "、".join(record["pinning"]) + " 仍把该端指回旧上游" + note
        if record["target_base_upstream"] == old:
            return "holds_old", "当前目标基底仍使用旧上游" + note
        return "holds_old", "当前目标仍指向旧上游" + note
    if record["target_upstream"] == new:
        if record["applied_current_upstream"] == new and record["open_seq"] is None:
            return "moved", "已在当前目标上签收新上游"
        if record["open_seq"] is not None:
            return "pending", f"新上游领取件 #{record['open_seq']} 已发放，尚未签收" + note
        return "pending", "当前目标已是新上游，但尚无该目标上的应用回执" + note
    return "other_upstream", f"当前目标指向第三种上游 {record['target_upstream']}"


def _retain(nodes, old, new):
    routes = set()
    for node in nodes:
        for field in ("target_upstream", "applied_upstream"):
            if node[field]:
                routes.add(node[field])
    ordered = [name for name in (old, new) if name in routes]
    return ordered + sorted(routes - set(ordered))


def _conclusion(evaluation):
    old, new = evaluation["old_upstream"], evaluation["new_upstream"]
    total = evaluation["counts"]["total"]
    blocked = len(evaluation["blockers"])
    if evaluation["recommendation"] == "retire_old":
        return (f"可退役 {old}，只保留 {new}：全部 {total} 个订阅端都在当前目标上签收了新上游，"
                "且没有在途发布。")
    if evaluation["recommendation"] == "hold_both":
        return (f"仍需同时保留 {old} 与 {new}：{blocked} 个订阅端（或发布状态）尚未完成迁移，"
                f"其中仍有证据指向 {old}，也已有证据或目标指向 {new}。")
    if evaluation["recommendation"] == "hold_old":
        return (f"必须继续保留 {old}：{blocked} 个订阅端（或发布状态）尚未完成迁移，"
                f"{new} 当前没有已签收或在途的应用证据。")
    return (f"旧上游 {old} 已无直接应用证据，但退役门槛未满足：{blocked} 个订阅端（或发布状态）"
            f"仍需核对。暂保留 {new}。")


def evaluate(db, slug, number):
    handoff = get(db, slug, number)
    old, new = handoff["old_upstream"], handoff["new_upstream"]
    active = targets.active(db, slug)
    nodes = [_node(db, slug, subscriber, old, new) for subscriber in subscribers.list_subscribers(db, slug)]
    blockers = [node for node in nodes if node["status"] != "moved"]
    if active:
        blockers.append({
            "node": None, "status": "release_in_flight",
            "reason": f"发布 #{active['id']} 仍在{active['stage']}阶段，受众尚未稳定",
        })
    counts = {name: 0 for name in ("moved", "pending", "holds_old", "offline", "no_target", "other_upstream")}
    for node in nodes:
        counts[node["status"]] += 1
    counts["total"] = len(nodes)
    retain = _retain(nodes, old, new)
    if not blockers:
        recommendation = "retire_old"
    elif old in retain and new in retain:
        recommendation = "hold_both"
    elif old in retain:
        recommendation = "hold_old"
    else:
        recommendation = "hold_new"
    evaluation = {
        "handoff": handoff["id"], "slug": slug, "old_upstream": old, "new_upstream": new,
        "opened_ms": handoff["opened_ms"], "closed_ms": handoff["closed_ms"], "outcome": handoff["outcome"],
        "stable_release": channels.get(db, slug)["stable_release"],
        "active_release": active["id"] if active else None,
        "recommendation": recommendation, "retain_paths": retain,
        "counts": counts, "nodes": nodes, "blockers": blockers,
        "ready": not blockers,
    }
    evaluation["message"] = _conclusion(evaluation)
    return evaluation


def _evidence(evaluation):
    return {
        "old_upstream": evaluation["old_upstream"], "new_upstream": evaluation["new_upstream"],
        "recommendation": evaluation["recommendation"], "retain_paths": evaluation["retain_paths"],
        "counts": evaluation["counts"], "stable_release": evaluation["stable_release"],
        "active_release": evaluation["active_release"], "message": evaluation["message"],
        "nodes": [{
            "node": node["node"], "status": node["status"], "target_upstream": node["target_upstream"],
            "applied_upstream": node["applied_upstream"], "pinning": node["pinning"], "reason": node["reason"],
        } for node in evaluation["nodes"]],
    }


def report(db, slug, number):
    handoff = get(db, slug, number)
    return {
        "handoff": handoff,
        "evaluation": evaluate(db, slug, number),
        "evidence": json.loads(handoff["evidence"]) if handoff["evidence"] else None,
    }


def close(db, now, slug, number, action):
    handoff = get(db, slug, number)
    if handoff["outcome"] is not None:
        raise conflict("handoff_closed", "该交接已结案，不能重复处理")
    evaluation = evaluate(db, slug, number)
    if action == "retire" and evaluation["recommendation"] != "retire_old":
        names = [node["node"] or node["reason"] for node in evaluation["blockers"][:6]]
        raise conflict(
            "handoff_blocked",
            f"不能退役 {handoff['old_upstream']}：" + "；".join(names) +
            f"。应继续保留：" + "、".join(evaluation["retain_paths"]),
        )
    outcome = "retired" if action == "retire" else "canceled"
    evidence = canonical(_evidence(evaluation))
    db.execute(
        "UPDATE upstream_handoffs SET closed_ms = ?, outcome = ?, evidence = ? WHERE id = ?",
        (now, outcome, evidence, number),
    )
    events.record(
        db, slug, now, f"handoff_{outcome}", handoff=number,
        old=handoff["old_upstream"], new=handoff["new_upstream"],
        retain=evaluation["retain_paths"], blockers=[node["node"] for node in evaluation["blockers"] if node["node"]],
    )
    return report(db, slug, number)
