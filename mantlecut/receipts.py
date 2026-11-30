import hmac
import re

from . import events, offers, targets
from .errors import Rejected, conflict
from .inputs import integer, short_text

HEX = re.compile(r"[0-9a-f]{64}\Z")

# 单次批量签收允许的最大条目数，与 HTTP 主体上限保持同一量级
MAX_BATCH = 64

# 逐件结果：首次成功入账、旧回执安全重送、请求被拒需修正、领取件失效需重新领取
RECORDED, REPLAYED, REFUSED, REPULL = "recorded", "replayed", "refused", "repull"

# 必须重新领取或重新同步后才能继续的错误，其余为修正请求后即可按原序号重提
_REPULL_CODES = frozenset({
    "not_found", "digest_mismatch", "receipt_conflict",
    "offer_expired", "superseded_offer", "paused_subscriber",
})


def _accept_one(db, now, subscriber, seq, fingerprint, result, reason):
    """处理单条回执，成功返回落账结果，业务冲突抛出 Rejected。"""
    slug, node = subscriber["slug"], subscriber["node"]
    seq = integer(seq, 1, 2**63 - 1, "领取序号")
    if not isinstance(fingerprint, str) or not HEX.fullmatch(fingerprint):
        raise Rejected("invalid_digest", "sha256 应为 64 位小写十六进制摘要")
    if result == "rejected":
        reason = short_text(reason, "拒绝原因", 280)
    elif result != "applied" or reason is not None:
        raise Rejected("invalid_receipt", "回执状态使用 applied 或 rejected，只有拒绝需要原因")
    offer = offers.get_owned(db, slug, node, seq)
    if not hmac.compare_digest(offer["sha256"], fingerprint):
        raise conflict("digest_mismatch", "回执摘要与领取字节不一致")
    existing = db.execute("SELECT * FROM receipts WHERE seq = ?", (seq,)).fetchone()
    if existing:
        if (existing["result"], existing["reason"]) != (result, reason):
            raise conflict("receipt_conflict", "领取件已有不同终态回执")
        return dict(existing, replayed=True)
    if subscriber["paused"]:
        raise conflict("paused_subscriber", "订阅端处于暂停状态")
    if offer["state"] == "expired" or (offer["state"] == "open" and offer["expires_ms"] <= now):
        raise conflict("offer_expired", "领取件已过期，请重新领取")
    desired = targets.for_node(db, slug, node)
    if offer["state"] != "open" or desired is None or desired["id"] != offer["release"]:
        raise conflict("superseded_offer", "领取件的发布目标已改变")
    db.execute("INSERT INTO receipts(seq, sha256, result, reason, received_ms) VALUES (?, ?, ?, ?, ?)", (seq, fingerprint, result, reason, now))
    db.execute("UPDATE offers SET state = ? WHERE seq = ?", (result, seq))
    events.record(db, slug, now, "receipt_recorded", node=node, seq=seq, release=offer["release"], result=result)
    return {"seq": seq, "sha256": fingerprint, "result": result, "reason": reason, "received_ms": now, "replayed": False}


def accept(db, now, subscriber, seq, fingerprint, result, reason):
    return _accept_one(db, now, subscriber, seq, fingerprint, result, reason)


def _failure(index, seq, exc):
    action = "repull" if exc.code in _REPULL_CODES else "revise"
    status = REPULL if action == "repull" else REFUSED
    entry = {"index": index, "status": status, "error": exc.code, "message": str(exc), "action": action}
    if isinstance(seq, int) and type(seq) is int:
        entry["seq"] = seq
    return entry


def accept_batch(db, now, subscriber, items):
    """在同一事务内逐件签收混合批次，任何单件失败都不影响其余条目。

    重送的回执命中既有终态时原样返回且不重复落账；领取件已失效或本地视图
    与服务端不一致时给出 repull 指引，字段形状问题给出 revise 指引。
    """
    if not isinstance(items, list):
        raise Rejected("invalid_batch", "批量签收主体需要名为 items 的回执数组", 400)
    if not items:
        raise Rejected("invalid_batch", "批量签收至少包含一条回执", 400)
    if len(items) > MAX_BATCH:
        raise Rejected("batch_too_large", f"单批最多 {MAX_BATCH} 条回执", 400)
    if any(not isinstance(item, dict) for item in items):
        raise Rejected("invalid_batch_entry", "批次中的每条回执都必须是 JSON 对象", 400)

    results = []
    summary = {RECORDED: 0, REPLAYED: 0, REFUSED: 0, REPULL: 0}
    for index, item in enumerate(items):
        try:
            outcome = _accept_one(
                db, now, subscriber,
                item.get("seq"), item.get("sha256"), item.get("result"), item.get("reason"),
            )
        except Rejected as exc:
            entry = _failure(index, item.get("seq"), exc)
        else:
            status = REPLAYED if outcome["replayed"] else RECORDED
            entry = {"index": index, "status": status, **outcome}
        results.append(entry)
        summary[entry["status"]] += 1
    return {"received": len(items), "summary": summary, "results": results}
