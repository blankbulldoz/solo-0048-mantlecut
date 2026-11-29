"""回主后的备站事实交接。

备站记录的应用事实被复核后落为 *恢复证据*：它是只读的审计与运维信息，
不会改写发布阶段，也不计入扩大/切稳门槛——发布链仍由主站自己的领取与回执管理。
复核以主站按当前登记人群重新合成的字节摘要为准，备站无法让端获得它没有的版本。
"""

import hmac
import json

from . import channels, events, subscribers, wire
from .errors import Rejected, conflict


def _require(condition, code, message):
    if not condition:
        raise Rejected(code, message)


def list_evidence(db, slug):
    channels.get(db, slug)
    rows = db.execute(
        "SELECT * FROM recovery_evidence WHERE slug = ? ORDER BY id", (slug,),
    ).fetchall()
    return {"slug": slug, "evidence": [dict(row) for row in rows]}


def import_report(db, now, report):
    _require(isinstance(report, dict), "invalid_report", "交接报告必须是 JSON 对象")
    _require(report.get("kind") == "mantlecut-standby-report", "invalid_report", "不是备站交接报告")
    slug = report.get("slug")
    channels.get(db, slug)
    bundle_id = report.get("bundle_id")
    _require(isinstance(bundle_id, str) and len(bundle_id) == 64, "invalid_report", "报告缺少保留包标识")
    entries = report.get("receipts")
    _require(isinstance(entries, list), "invalid_report", "报告缺少回执清单")

    verified = []
    for index, item in enumerate(entries):
        where = f"第 {index + 1} 条"
        node = item.get("node")
        _require(isinstance(node, str) and node, "invalid_report", f"{where} 缺少订阅端")
        result = item.get("result")
        _require(result in ("applied", "rejected"), "invalid_report", f"{where} 回执状态非法")
        release, revision = item.get("release"), item.get("revision")
        seq, fingerprint = item.get("seq"), item.get("sha256")
        received_ms = item.get("received_ms")
        _require(isinstance(seq, int) and seq >= 1, "invalid_report", f"{where} 领取序号非法")
        _require(isinstance(fingerprint, str) and len(fingerprint) == 64, "invalid_report", f"{where} 摘要非法")
        _require(isinstance(received_ms, int) and received_ms >= 0, "invalid_report", f"{where} 时间非法")
        if result == "rejected":
            _require(isinstance(item.get("reason"), str) and item["reason"], "invalid_report", f"{where} 拒绝原因缺失")

        row = db.execute(
            "SELECT * FROM releases WHERE slug = ? AND id = ?", (slug, release),
        ).fetchone()
        if row is None:
            raise conflict("unknown_release", f"{where} 引用的发布 {release} 不在主站历史中")
        if row["revision"] != revision:
            raise conflict("revision_mismatch", f"{where} 发布与版本血缘不一致")
        subscriber = subscribers.get(db, slug, node)
        rev_row = db.execute("SELECT base, layers FROM revisions WHERE slug = ? AND id = ?", (slug, revision)).fetchone()
        if rev_row is None:
            raise conflict("unknown_revision", f"{where} 引用的版本 {revision} 不在主站目录中")
        _, _, payload = wire.compile_for(
            json.loads(rev_row["base"]), json.loads(rev_row["layers"]), subscriber["tags"], subscriber["wire"],
        )
        if not hmac.compare_digest(wire.digest(payload), fingerprint):
            raise conflict("artifact_unverified", f"{where} 端 {node} 的制品无法由主站重合成，拒绝入账")
        verified.append((slug, bundle_id, node, release, revision, seq, fingerprint,
                         result, item.get("reason"), received_ms))

    imported, skipped = [], 0
    for slug_, bundle, node, release, revision, seq, fingerprint, result, reason, received_ms in verified:
        cursor = db.execute(
            """INSERT OR IGNORE INTO recovery_evidence
               (slug, bundle_id, node, release, revision, offer_seq, sha256, result, reason, received_ms, imported_ms)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (slug_, bundle, node, release, revision, seq, fingerprint, result, reason, received_ms, now),
        )
        if cursor.rowcount:
            imported.append({"node": node, "release": release, "revision": revision,
                             "sha256": fingerprint, "result": result, "received_ms": received_ms})
            events.record(
                db, slug_, now, "recovery_evidence_imported",
                bundle_id=bundle, node=node, release=release, revision=revision, result=result,
            )
        else:
            skipped += 1
    return {
        "slug": slug, "bundle_id": bundle_id, "imported": len(imported),
        "duplicates": skipped, "evidence": imported,
        "note": "恢复证据仅用于审计与运维，不计入发布门槛，发布链仍由主站回执驱动",
    }
