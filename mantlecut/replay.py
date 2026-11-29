"""按历史审计边界重建适用目标。

当前发布页只能回答“现在能取到什么”。事故复盘中经常需要回答“在第 N 号
审计事件那一刻，某个端究竟能取到什么”。本模块只信任不可变的审计事件序列，
把截至某条边界事件（含）的事件按持久事件号顺序重放，重建出当时的发布、
席位、端暂停状态、领取件状态与回执，再用与实时路径一致的规则计算当时的
适用目标，并尽可能重放当时可分发的确定字节。

事件表只追加、不修改，因此即使服务已经运行到更晚的状态，重放结果仍固定在
边界时刻。版本内容、端标签/协议、席位冻结名单和领取字节这些一旦写入即不
再改变的事实，直接从当前表读取并与重放状态交叉核对；任何无法证实的事实都
显式列入 missing，而不是用当前状态猜测。
"""

import base64
import json

from . import channels, wire
from .errors import Rejected, conflict, missing
from .inputs import identifier


def _snapshot():
    return {
        "subscribers": {},          # node -> {"paused": bool}
        "releases": {},             # release id -> {"stage", "revision", "widened_ms", "ended_ms"}
        "stable_release": None,
        "offers": {},               # seq -> {"node", "release", "state"}
        "receipts": {},             # seq -> {"result", "at_ms"}
    }


def _replay(events):
    state = _snapshot()
    for event in events:
        kind, detail, at_ms = event["kind"], event["detail"], event["at_ms"]
        if kind == "subscriber_registered":
            state["subscribers"][detail["node"]] = {"paused": False}
        elif kind == "subscriber_paused":
            state["subscribers"][detail["node"]]["paused"] = True
            # 暂停会在同一事务里终结该端所有未结领取件（见 subscribers.change_pause）。
            for offer in state["offers"].values():
                if offer["node"] == detail["node"] and offer["state"] == "open":
                    offer["state"] = "superseded"
        elif kind == "subscriber_resumed":
            state["subscribers"][detail["node"]]["paused"] = False
        elif kind == "release_started":
            state["releases"][detail["release"]] = {
                "stage": "trial", "revision": detail["revision"],
                "widened_ms": None, "ended_ms": None,
            }
        elif kind == "release_wide":
            state["releases"][detail["release"]].update(stage="wide", widened_ms=at_ms)
        elif kind == "release_stable":
            state["releases"][detail["release"]].update(stage="stable", ended_ms=at_ms)
            state["stable_release"] = detail["release"]
        elif kind == "release_withdrawn":
            state["releases"][detail["release"]].update(stage="withdrawn", ended_ms=at_ms)
        elif kind == "offer_issued":
            state["offers"][detail["seq"]] = {
                "node": detail["node"], "release": detail["release"], "state": "open",
            }
        elif kind in ("offer_expired", "offer_superseded"):
            state["offers"][detail["seq"]]["state"] = kind.removeprefix("offer_")
        elif kind == "receipt_recorded":
            state["offers"][detail["seq"]]["state"] = detail["result"]
            state["receipts"][detail["seq"]] = {"result": detail["result"], "at_ms": at_ms}
    return state


def _boundary(db, slug, boundary_id):
    row = db.execute("SELECT * FROM events WHERE id = ?", (boundary_id,)).fetchone()
    if row is None:
        raise missing("审计边界事件")
    if row["slug"] != slug:
        raise conflict("boundary_outside_channel", "该审计边界事件不属于当前配置线")
    rows = db.execute(
        "SELECT * FROM events WHERE slug = ? AND id <= ? ORDER BY id ASC", (slug, boundary_id),
    ).fetchall()
    events = [dict(row, detail=json.loads(row["detail"])) for row in rows]
    return dict(row), events


def _target_at(db, state, slug, node):
    """与 targets.for_node 同规则，但全部基于重放状态和冻结席位。"""
    active_id = next(
        (rid for rid, release in state["releases"].items() if release["stage"] in ("trial", "wide")),
        None,
    )
    if active_id is not None:
        seat = db.execute(
            "SELECT trial FROM seats WHERE release = ? AND node = ?", (active_id, node),
        ).fetchone()
        release = state["releases"][active_id]
        if seat and (seat["trial"] or release["stage"] == "wide"):
            return {"id": active_id, "revision": release["revision"], "stage": release["stage"]}
    if state["stable_release"] is None:
        return None
    stable_id = state["stable_release"]
    return {
        "id": stable_id, "revision": state["releases"][stable_id]["revision"], "stage": "stable",
    }


def _theoretical(db, state, slug, node, target, missing):
    subscriber = subscribers_row(db, slug, node)
    if subscriber is None:
        missing.append({
            "fact": "subscriber_registration", "code": "not_registered_at_boundary",
            "message": "该订阅端在边界时刻尚未登记，无法确定标签与协议，重放不出可分发字节",
        })
        return None
    revision_row = db.execute(
        "SELECT * FROM revisions WHERE slug = ? AND id = ?", (slug, target["revision"]),
    ).fetchone()
    if revision_row is None:
        missing.append({
            "fact": "revision_content", "code": "revision_absent",
            "message": f"适用版本 #{target['revision']} 的内容已无法从状态库读取",
        })
        return None
    tags = json.loads(subscriber["tags"])
    try:
        value, matched, payload = wire.compile_for(
            json.loads(revision_row["base"]), json.loads(revision_row["layers"]),
            tags, subscriber["wire"],
        )
    except Rejected as exc:
        missing.append({
            "fact": "wire_encoding", "code": exc.code,
            "message": f"该端协议代际 {subscriber['wire']} 无法表达目标配置：{exc}",
        })
        return None
    return {
        "release": target["id"], "revision": target["revision"], "stage": target["stage"],
        "wire": subscriber["wire"], "matched": matched, "effective": value,
        "sha256": wire.digest(payload), "body_b64": base64.b64encode(payload).decode("ascii"),
        "payload_text": payload.decode("utf-8"),
    }


def subscribers_row(db, slug, node):
    return db.execute(
        "SELECT * FROM subscribers WHERE slug = ? AND node = ?", (slug, node),
    ).fetchone()


def _claimed(db, state, slug, node, boundary_ms, missing):
    seqs = [seq for seq, offer in state["offers"].items() if offer["node"] == node]
    result = []
    for seq in sorted(seqs):
        row = db.execute(
            """SELECT o.*, r.revision FROM offers o JOIN releases r ON r.id = o.release
               WHERE o.seq = ?""", (seq,),
        ).fetchone()
        if row is None:
            missing.append({
                "fact": "offer_payload", "code": "offer_absent",
                "message": f"审计记录显示曾领取 #{seq}，但领取字节已无法从状态库读取",
            })
            continue
        replay_state = state["offers"][seq]
        stored_state = replay_state["state"]
        expired_at_boundary = stored_state == "open" and row["expires_ms"] <= boundary_ms
        receipt = state["receipts"].get(seq)
        payload = row["payload"]
        result.append({
            "seq": seq, "release": row["release"], "revision": row["revision"],
            "state": stored_state, "expired_at_boundary": expired_at_boundary,
            "issued_ms": row["issued_ms"], "expires_ms": row["expires_ms"],
            "sha256": row["sha256"], "body_b64": base64.b64encode(payload).decode("ascii"),
            "payload_text": payload.decode("utf-8"),
            "receipt": None if receipt is None else {"result": receipt["result"], "received_ms": receipt["at_ms"]},
        })
    return result


def node_report(db, state, slug, node, boundary_ms, missing):
    registered = node in state["subscribers"]
    paused = state["subscribers"].get(node, {}).get("paused")
    target = _target_at(db, state, slug, node) if registered else None
    report = {
        "node": node, "registered_at_boundary": registered,
        "paused_at_boundary": bool(paused), "target": target,
        "theoretical": None, "claimed": [], "missing": [],
    }
    node_missing = []
    if not registered:
        node_missing.append({
            "fact": "subscriber_registration", "code": "not_registered_at_boundary",
            "message": "该订阅端在边界时刻尚未登记，没有适用目标，也不存在可分发字节",
        })
        report["missing"] = node_missing
        missing.extend(node_missing)
        return report
    if target is None:
        node_missing.append({
            "fact": "applicable_release", "code": "no_target_at_boundary",
            "message": "边界时刻该配置线没有在途适用发布，也没有可回退的稳态版本",
        })
    else:
        theoretical = _theoretical(db, state, slug, node, target, node_missing)
        report["theoretical"] = theoretical
    report["claimed"] = _claimed(db, state, slug, node, boundary_ms, node_missing)
    if paused:
        node_missing.append({
            "fact": "pull_availability", "code": "paused_at_boundary",
            "message": "端在边界时刻处于暂停状态：理论目标与字节可复算，但当时实际 pull 只会得到 paused，不会发新领取件",
        })
    report["missing"] = node_missing
    missing.extend(node_missing)
    return report


def rebuild(db, slug, boundary_id, node=None):
    """按边界事件重建。node 给定时返回单端报告，否则返回整条配置线。"""
    channels.get(db, slug)
    if node is not None:
        identifier(node, "订阅端 ID")
    boundary, events = _boundary(db, slug, boundary_id)
    state = _replay(events)
    boundary_ms = boundary["at_ms"]
    same_ms = [
        {"id": event["id"], "kind": event["kind"], "detail": event["detail"]}
        for event in events if event["at_ms"] == boundary_ms
    ]
    missing = []
    if node is not None:
        nodes = [node_report(db, state, slug, node, boundary_ms, missing)]
    else:
        nodes = [
            node_report(db, state, slug, candidate, boundary_ms, missing)
            for candidate in sorted(state["subscribers"])
        ]
    return {
        "channel": slug,
        "boundary": {
            "event_id": boundary["id"], "at_ms": boundary_ms, "kind": boundary["kind"],
            "detail": json.loads(boundary["detail"]),
            "same_millisecond_events": same_ms,
            "replayed_event_count": len(events),
        },
        "nodes": nodes,
        "node": nodes[0] if node is not None else None,
        "missing_facts": missing,
    }
