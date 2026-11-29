"""应用证明：收集代理回报的有效值，并与该次下发字节中的值对照。

证明绑定领取件序号和字节摘要，只覆盖该次下发实际编码出的字段。订阅端在登记时
声明可回报字段；没有声明的端保持旧的「只有 applied、没有证明」语义。
"""

import json

from . import cohorts
from .documents import canonical
from .errors import Rejected, missing

SCOPES = {
    1: ("poll_s", "flush_s", "inflight", "burst", "upstream", "sampling"),
    2: ("poll_ms", "flush_ms", "inflight", "burst", "upstream", "sampling", "compression"),
}

PROOF_LABELS = {
    "match": "证明一致", "mismatch": "证明有差异", "unattested": "无应用证明", "pending": "待应用",
}


def normalize_scope(value, protocol):
    """校验订阅端允许回报的字段清单；空清单表示不收集证明。"""
    catalog = SCOPES[protocol]
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > len(catalog):
        raise Rejected("invalid_attest_scope", f"证明范围使用至多 {len(catalog)} 个字段名的数组")
    for name in value:
        if not isinstance(name, str) or name not in catalog:
            raise Rejected("invalid_attest_scope", "证明范围含该协议代际不可观察的字段")
    if len(set(value)) != len(value):
        raise Rejected("duplicate_attest_field", "证明范围中的字段不得重复")
    return list(value)


def _delivered(offer):
    try:
        value = json.loads(offer["payload"].decode("utf-8"))
    except (UnicodeError, ValueError) as exc:  # 领取件字节由本服务编码，正常不可达
        raise Rejected("invalid_offer_payload", "领取件字节无法解析") from exc
    if not isinstance(value, dict):
        raise Rejected("invalid_offer_payload", "领取件字节应为 JSON 对象")
    return value


def collect(subscriber, offer, reported):
    """按订阅端范围校验回报字段，并计算与下发值的差异。"""
    scope = subscriber["attest"]
    if not scope:
        raise Rejected("attestation_not_allowed", "该订阅端未开通应用证明回报")
    if not isinstance(reported, dict) or not reported:
        raise Rejected("invalid_attestation", "应用证明使用至少一个字段的对象")
    delivered = _delivered(offer)
    observable = [name for name in scope if name in delivered]
    unobservable = [name for name in scope if name not in delivered]
    for name, value in reported.items():
        if name not in scope:
            raise Rejected("attestation_field_denied", f"字段 {name} 不在该订阅端的证明范围内")
        if name not in delivered:
            raise Rejected("attestation_field_unobservable", f"该次下发不含字段 {name}")
        if type(value) is not type(delivered[name]):
            raise Rejected("attestation_type", f"字段 {name} 的类型与下发值不一致")
    differences = [
        {"field": name, "delivered": delivered[name], "reported": reported[name]}
        for name in sorted(reported) if reported[name] != delivered[name]
    ]
    return {
        "scope": list(scope),
        "delivered": {name: delivered[name] for name in sorted(observable)},
        "reported": {name: reported[name] for name in sorted(reported)},
        "omitted": [name for name in observable if name not in reported],
        "unobservable": unobservable,
        "matches": not differences,
        "differences": differences,
    }


def same(stored, fresh):
    keys = ("scope", "delivered", "reported", "omitted", "unobservable", "matches", "differences")
    return all(stored[key] == fresh[key] for key in keys)


def store(db, seq, record, now):
    db.execute(
        """INSERT INTO attestations(sequence, scope, delivered, reported, omitted, unobservable, matches, differences, recorded_ms)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            seq,
            canonical(record["scope"]),
            canonical(record["delivered"]),
            canonical(record["reported"]),
            canonical(record["omitted"]),
            canonical(record["unobservable"]),
            1 if record["matches"] else 0,
            canonical(record["differences"]),
            now,
        ),
    )


def _decode(row):
    return {
        "sequence": row["sequence"],
        "release": row["release"],
        "revision": row["revision"],
        "sha256": row["sha256"],
        "recorded_ms": row["recorded_ms"],
        "scope": json.loads(row["scope"]),
        "delivered": json.loads(row["delivered"]),
        "reported": json.loads(row["reported"]),
        "omitted": json.loads(row["omitted"]),
        "unobservable": json.loads(row["unobservable"]),
        "matches": bool(row["matches"]),
        "differences": json.loads(row["differences"]),
    }


def _select():
    return """SELECT a.sequence, a.scope, a.delivered, a.reported, a.omitted, a.unobservable,
                     a.matches, a.differences, a.recorded_ms,
                     o.release, o.sha256, r.revision
              FROM attestations a
              JOIN offers o ON o.seq = a.sequence
              JOIN releases r ON r.id = o.release"""


def evidence_for_seq(db, seq):
    row = db.execute(f"{_select()} WHERE a.sequence = ?", (seq,)).fetchone()
    return _decode(row) if row else None


def evidence_list(db, slug, node, release=None):
    query = f"{_select()} WHERE o.slug = ? AND o.node = ?"
    params = [slug, node]
    if release is not None:
        query += " AND o.release = ?"
        params.append(release)
    query += " ORDER BY a.sequence DESC LIMIT 100"
    return [_decode(row) for row in db.execute(query, params).fetchall()]


def _proof(applied, record):
    if applied is None:
        return "pending"
    if record is None:
        return "unattested"
    return "match" if record["matches"] else "mismatch"


def release_evidence(db, slug, number):
    """按发布范围汇总证据。范围是冻结席位加上该发布上其他实际应用过的端。"""
    release = db.execute("SELECT * FROM releases WHERE slug = ? AND id = ?", (slug, number)).fetchone()
    if release is None:
        raise missing("发布")
    seats = cohorts.status(db, number)
    entries = []
    covered = set()
    for seat in seats:
        seq = seat["applied_seq"]
        record = evidence_for_seq(db, seq) if seq is not None else None
        entries.append({
            "node": seat["node"], "rank": seat["rank"], "trial": seat["trial"],
            "paused": seat["paused"], "seat": True, "applied_seq": seq,
            "attestation": record, "proof": _proof(seq, record),
        })
        covered.add(seat["node"])
    applied = db.execute(
        """SELECT node, MAX(seq) AS seq FROM offers
           WHERE slug = ? AND release = ? AND state = 'applied' GROUP BY node""",
        (slug, number),
    ).fetchall()
    for row in applied:
        if row["node"] in covered:
            continue
        record = evidence_for_seq(db, row["seq"])
        entries.append({
            "node": row["node"], "rank": None, "trial": False,
            "paused": False, "seat": False, "applied_seq": row["seq"],
            "attestation": record, "proof": _proof(row["seq"], record),
        })
    proofs = [entry["proof"] for entry in entries]
    return {
        "release": number,
        "revision": release["revision"],
        "stage": release["stage"],
        "seats": entries,
        "counts": {
            "pending": proofs.count("pending"),
            "applied": len(proofs) - proofs.count("pending"),
            "matched": proofs.count("match"),
            "mismatched": proofs.count("mismatch"),
            "unattested": proofs.count("unattested"),
        },
    }


def summary(record):
    """给列表视图使用的紧凑证明摘要，完整内容仍可通过证据接口读取。"""
    if record is None:
        return None
    return {
        "matches": record["matches"],
        "proof": "match" if record["matches"] else "mismatch",
        "reported": record["reported"],
        "omitted": record["omitted"],
        "differences": record["differences"],
    }
