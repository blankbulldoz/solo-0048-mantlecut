import base64
import hashlib

from .documents import canonical
from .errors import Rejected
from .rules import resolve


def digest(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def blockers(value, protocol):
    """列出该协议代际无法表达的字段；空列表表示可以完整下发。"""
    if protocol == 1:
        found = []
        if value.get("compression", "off") != "off":
            found.append({
                "code": "legacy_compression", "fields": ["compression"],
                "message": f"代际 1 无法表达 compression={value['compression']}",
            })
        coarse = [name for name in ("poll_ms", "flush_ms") if value[name] % 1000]
        if coarse:
            found.append({
                "code": "legacy_precision", "fields": coarse,
                "message": "代际 1 只支持整数秒：" + "、".join(f"{name}={value[name]}" for name in coarse),
            })
        return found
    if protocol == 2:
        return []
    return [{"code": "unknown_protocol", "fields": [], "message": "代际使用 1 或 2"}]


def encode(value, protocol):
    issues = blockers(value, protocol)
    if issues:
        raise Rejected(issues[0]["code"], issues[0]["message"])
    if protocol == 1:
        data = {k: v for k, v in value.items() if k not in {"poll_ms", "flush_ms", "compression"}}
        data.update(poll_s=value["poll_ms"] // 1000, flush_s=value["flush_ms"] // 1000)
    else:
        data = value
    return canonical(data).encode("utf-8")


def compile_for(base, layers, tags, protocol):
    value, matched = resolve(base, layers, tags)
    payload = encode(value, protocol)
    return value, matched, payload


def readiness(base, layers, tags, protocol):
    """说明该端为何还不能表达这份配置；可以完整表达时返回 None。

    与 `encode` 使用同一套规则，因此“未就绪”就是“领取会被拒绝”的同一条件。
    """
    try:
        value, matched = resolve(base, layers, tags)
    except Rejected as exc:
        return {"code": exc.code, "message": str(exc), "fields": [], "matched": []}
    issues = blockers(value, protocol)
    if not issues:
        return None
    return {
        "code": issues[0]["code"],
        "message": "；".join(item["message"] for item in issues),
        "fields": [name for item in issues for name in item["fields"]],
        "matched": matched,
    }


def pack(payload):
    return {"body_b64": base64.b64encode(payload).decode("ascii"), "sha256": digest(payload)}
