import hmac
import re

from . import attest, events, offers, targets
from .errors import Rejected, conflict
from .inputs import integer, short_text

HEX = re.compile(r"[0-9a-f]{64}\Z")


def accept(db, now, subscriber, seq, fingerprint, result, reason, reported=None):
    slug, node = subscriber["slug"], subscriber["node"]
    seq = integer(seq, 1, 2**63 - 1, "领取序号")
    if not isinstance(fingerprint, str) or not HEX.fullmatch(fingerprint):
        raise Rejected("invalid_digest", "sha256 应为 64 位小写十六进制摘要")
    if result == "rejected":
        reason = short_text(reason, "拒绝原因", 280)
        if reported is not None:
            raise Rejected("attestation_not_allowed", "只有成功应用可以附带证明")
    elif result != "applied" or reason is not None:
        raise Rejected("invalid_receipt", "回执状态使用 applied 或 rejected，只有拒绝需要原因")
    offer = offers.get_owned(db, slug, node, seq)
    if not hmac.compare_digest(offer["sha256"], fingerprint):
        raise conflict("digest_mismatch", "回执摘要与领取字节不一致")
    fresh = attest.collect(subscriber, offer, reported) if reported is not None else None
    existing = db.execute("SELECT * FROM receipts WHERE seq = ?", (seq,)).fetchone()
    if existing:
        if (existing["result"], existing["reason"]) != (result, reason):
            raise conflict("receipt_conflict", "领取件已有不同终态回执")
        if fresh is not None:
            stored = attest.evidence_for_seq(db, seq)
            if stored is not None and not attest.same(stored, fresh):
                raise conflict("attestation_conflict", "领取件已记录不同的应用证明")
        return dict(existing, replayed=True, attestation=attest.evidence_for_seq(db, seq))
    if subscriber["paused"]:
        raise conflict("paused_subscriber", "订阅端处于暂停状态")
    if offer["state"] == "expired" or (offer["state"] == "open" and offer["expires_ms"] <= now):
        raise conflict("offer_expired", "领取件已过期，请重新领取")
    desired = targets.for_node(db, slug, node)
    if offer["state"] != "open" or desired is None or desired["id"] != offer["release"]:
        raise conflict("superseded_offer", "领取件的发布目标已改变")
    db.execute("INSERT INTO receipts(seq, sha256, result, reason, received_ms) VALUES (?, ?, ?, ?, ?)", (seq, fingerprint, result, reason, now))
    db.execute("UPDATE offers SET state = ? WHERE seq = ?", (result, seq))
    if fresh is not None:
        attest.store(db, seq, fresh, now)
        events.record(db, slug, now, "attestation_recorded", node=node, seq=seq, release=offer["release"],
                      matches=fresh["matches"], reported=sorted(fresh["reported"]), omitted=fresh["omitted"],
                      differences=fresh["differences"])
    events.record(db, slug, now, "receipt_recorded", node=node, seq=seq, release=offer["release"], result=result,
                  attested=fresh is not None)
    return {
        "seq": seq, "sha256": fingerprint, "result": result, "reason": reason,
        "received_ms": now, "replayed": False, "attestation": attest.evidence_for_seq(db, seq),
    }
