"""离线交付件，以及随下一次文件交换带回的应用结果。

站点每周只能交换一次文件，代理既不能直接拉取，也不能当即提交回执。本模块
把某一刻对该端有效的制品固定成可保存、可搬运的 JSON 文件，文件自身带发布、
版本、字节摘要和有效期；代理应用后把结果文件带回，由本模块逐条转成持久
事实。

带回的结果分成两类：

- 目标仍是该端当前灰度目标、字节也未变：计入本轮门槛。
- 目标已撤回、换版或根本不在途：只作为历史事实保留，不修改任何在途门槛。

结果文件按规范字节摘要去重，同一文件重收返回首次导入的结论，不重复落账。
"""

import base64
import json

from . import events, revisions, subscribers, targets, wire
from .documents import canonical, parse
from .errors import Rejected, conflict
from .inputs import integer, short_text

KIND = "mantlecut.delivery"
RESULT_KIND = "mantlecut.delivery-result"
VERSION = 1
LIFETIME_MS = 14 * 24 * 60 * 60 * 1000
MAX_FILES = 50


def filename(node):
    return f"mantlecut-{node}-delivery.json"


def _digest_text(value):
    return wire.digest(canonical(value).encode("utf-8"))


def _hex(value, label):
    if not isinstance(value, str) or not wire.HEX.fullmatch(value):
        raise Rejected("invalid_digest", f"{label}应为 64 位小写十六进制摘要")
    return value


def build(db, now, slug, node):
    """为指定代理打包本次交换可带走的文件。

    在途端拿到本轮目标；不属于本轮席位的端拿到稳态；若该端当前没有适用
    目标，仍生成空文件，用来确认“本次无需应用”。暂停中的端按既有权衡
    拒绝新交付，恢复后再生成。
    """
    subscriber = subscribers.get(db, slug, node)
    if subscriber["paused"]:
        raise conflict("paused_subscriber", "订阅端处于暂停状态，恢复后再生成交付件")
    target = targets.for_node(db, slug, node)
    revision = revisions.get(db, slug, target["revision"]) if target else None
    if revision is None:
        payload, matched = None, []
    else:
        _, matched, payload = wire.compile_for(revision["base"], revision["layers"], subscriber["tags"], subscriber["wire"])
    document = {
        "kind": KIND,
        "version": VERSION,
        "channel": slug,
        "node": node,
        "wire": subscriber["wire"],
        "built_ms": now,
        "expires_ms": now + LIFETIME_MS,
        "release": target["id"] if target else None,
        "revision": revision["id"] if revision else None,
        "sha256": wire.digest(payload) if payload else None,
        "body_b64": base64.b64encode(payload).decode("ascii") if payload else None,
        "matched": matched,
    }
    document["package"] = _digest_text(document)
    if target is not None and not db.execute("SELECT 1 FROM deliveries WHERE package = ?", (document["package"],)).fetchone():
        db.execute(
            """INSERT INTO deliveries(package, slug, node, release, revision, sha256, payload, built_ms, expires_ms, state)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'issued')""",
            (document["package"], slug, node, target["id"], revision["id"], document["sha256"], payload,
             document["built_ms"], document["expires_ms"]),
        )
        events.record(db, slug, now, "delivery_built", node=node, package=document["package"],
                      release=document["release"], revision=document["revision"], bytes=len(payload) if payload else 0)
    text = json.dumps(document, ensure_ascii=False, indent=2, sort_keys=True)
    return {"package": document["package"], "filename": filename(node), "content": document, "text": text}


def list_deliveries(db, slug, node, now):
    rows = db.execute(
        """SELECT d.package, d.release, d.revision, d.sha256, d.built_ms, d.expires_ms, d.state,
                  r.result, r.reason, r.received_ms, r.counted, r.note
           FROM deliveries d LEFT JOIN delivery_receipts r ON r.package = d.package
           WHERE d.slug = ? AND d.node = ? ORDER BY d.built_ms DESC, d.package LIMIT 40""",
        (slug, node),
    ).fetchall()
    result = []
    for row in rows:
        item = dict(row)
        if item["state"] == "issued" and item["expires_ms"] <= now:
            item["state"] = "expired"
        if item["counted"] is not None:
            item["counted"] = bool(item["counted"])
        result.append(item)
    return result


def accept(db, now, slug, node, value):
    """接收带回的结果文件。

    文件结构错误整份拒绝；单条结果不合法或指向不存在的交付件时记入 refused，
    不影响同一文件里的其他条目。
    """
    subscriber = subscribers.get(db, slug, node)
    if isinstance(value, str):
        value = parse(value)
    if not isinstance(value, dict):
        raise Rejected("invalid_result", "应用结果文件需要 JSON 对象")
    if value.get("kind") != RESULT_KIND or value.get("version") != VERSION:
        raise Rejected("invalid_result", "应用结果文件格式不受支持")
    if value.get("channel") != slug or value.get("node") != node:
        raise Rejected("invalid_result", "应用结果不属于该配置线或订阅端")
    files = value.get("files")
    if not isinstance(files, list) or len(files) > MAX_FILES:
        raise Rejected("invalid_result", f"files 使用至多 {MAX_FILES} 项的数组")
    digest = _digest_text(value)
    existing = db.execute(
        "SELECT * FROM delivery_imports WHERE slug = ? AND node = ? AND digest = ?", (slug, node, digest),
    ).fetchone()
    if existing is not None:
        return dict(json.loads(existing["report"]), replayed=True)
    accepted, refused, seen = [], [], set()
    for index, item in enumerate(files):
        try:
            accepted.append(_record(db, now, subscriber, item, index, seen))
        except Rejected as exc:
            refused.append({"index": index, "error": exc.code, "message": str(exc)})
    report = {"accepted": accepted, "refused": refused}
    db.execute(
        "INSERT INTO delivery_imports(slug, node, digest, received_ms, report) VALUES (?, ?, ?, ?, ?)",
        (slug, node, digest, now, canonical(report)),
    )
    events.record(db, slug, now, "delivery_imported", node=node, accepted=len(accepted), refused=len(refused),
                  counted=sum(1 for item in accepted if item["counted"]))
    return dict(report, replayed=False)


def _record(db, now, subscriber, item, index, seen):
    slug, node = subscriber["slug"], subscriber["node"]
    if not isinstance(item, dict):
        raise Rejected("invalid_result", "每条结果使用 JSON 对象")
    required = {"package_id", "release", "applied"}
    if set(item) - (required | {"reason"}) or not required <= set(item):
        raise Rejected("invalid_result", "每条结果需要 package_id、release、applied，可选 reason")
    package = _hex(item["package_id"], "交付件摘要")
    release = integer(item["release"], 1, 2**63 - 1, "发布编号")
    if not isinstance(item["applied"], bool):
        raise Rejected("invalid_result", "applied 使用布尔值")
    if package in seen:
        raise Rejected("duplicate_package", "同一交付件在本次结果中重复出现")
    seen.add(package)
    delivery = db.execute(
        "SELECT * FROM deliveries WHERE package = ? AND slug = ? AND node = ?", (package, slug, node),
    ).fetchone()
    if delivery is None:
        raise conflict("unknown_package", "结果指向的交付件不在本端记录中")
    if delivery["release"] != release:
        raise conflict("release_mismatch", "结果声明的发布与交付件不一致")
    if item["applied"]:
        result, reason = "applied", None
    else:
        result, reason = "rejected", short_text(item.get("reason") or "代理未应用", "拒绝原因", 280)
    prior = db.execute("SELECT * FROM delivery_receipts WHERE package = ?", (package,)).fetchone()
    if prior is not None:
        if (prior["result"], prior["reason"]) != (result, reason):
            raise conflict("receipt_conflict", "交付件已有不同终态应用结果")
        return _report(delivery, result, reason, counted=bool(prior["counted"]), note=prior["note"], replayed=True)
    counted, note = _classify(db, now, subscriber, delivery, result)
    db.execute(
        """INSERT INTO delivery_receipts(package, sha256, result, reason, received_ms, counted, note)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (package, delivery["sha256"], result, reason, now, int(counted), note),
    )
    db.execute("UPDATE deliveries SET state = ? WHERE package = ?", (result, package))
    events.record(db, slug, now, "delivery_recorded", node=node, package=package, release=delivery["release"],
                  revision=delivery["revision"], result=result, counted=counted)
    return _report(delivery, result, reason, counted=counted, note=note, replayed=False)


def _classify(db, now, subscriber, delivery, result):
    """判断这一条结果能计入当前灰度，还是只能留作历史事实。"""
    slug, node = subscriber["slug"], subscriber["node"]
    if result != "applied":
        return False, "应用被拒绝，记为历史事实，不计入灰度"
    target = targets.for_node(db, slug, node)
    if target is None or target["id"] != delivery["release"]:
        return False, "结果所属发布已不是该端当前目标，记为历史事实，不计入本轮灰度"
    if target["stage"] not in ("trial", "wide"):
        return False, "当前没有在途灰度，结果记为历史事实"
    seat = db.execute("SELECT trial FROM seats WHERE release = ? AND node = ?", (target["id"], node)).fetchone()
    if seat is None:
        return False, "该端不在本目标冻结席位中，结果记为历史事实"
    revision = revisions.get(db, slug, target["revision"])
    _, _, payload = wire.compile_for(revision["base"], revision["layers"], subscriber["tags"], subscriber["wire"])
    if wire.digest(payload) != delivery["sha256"]:
        return False, "当前目标字节已变化，旧交付结果不能替代当前目标的回执"
    if delivery["expires_ms"] <= now:
        return True, "交付件文件已过有效期，但目标与字节未变，仍计入本轮灰度"
    return True, "目标与字节一致，计入本轮灰度"


def _report(delivery, result, reason, *, counted, note, replayed):
    return {
        "package_id": delivery["package"], "release": delivery["release"], "revision": delivery["revision"],
        "result": result, "reason": reason, "counted": counted, "note": note, "replayed": replayed,
    }
