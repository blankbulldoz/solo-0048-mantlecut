import base64
import hashlib
import json

from .documents import canonical
from .errors import Rejected
from .rules import resolve


def digest(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def legacy_expressible(payload: bytes) -> bool:
    """已发放的制品字节是否仍能由代际 1 的整秒、无压缩表示。"""
    try:
        value = json.loads(payload.decode("utf-8"))
    except (ValueError, UnicodeError):
        return False
    if not isinstance(value, dict):
        return False
    if value.get("compression", "off") != "off":
        return False
    if "poll_s" in value or "flush_s" in value:
        seconds = (value.get("poll_s"), value.get("flush_s"))
        return all(type(item) is int and item > 0 for item in seconds)
    poll, flush = value.get("poll_ms"), value.get("flush_ms")
    if type(poll) is not int or type(flush) is not int:
        return False
    return poll % 1000 == 0 and flush % 1000 == 0


def encode(value, protocol):
    if protocol == 1:
        if value["compression"] != "off":
            raise Rejected("legacy_compression", "代际 1 无法表达配置指定的压缩方式")
        if value["poll_ms"] % 1000 or value["flush_ms"] % 1000:
            raise Rejected("legacy_precision", "代际 1 只支持整数秒的间隔与窗口")
        data = {k: v for k, v in value.items() if k not in {"poll_ms", "flush_ms", "compression"}}
        data.update(poll_s=value["poll_ms"] // 1000, flush_s=value["flush_ms"] // 1000)
    elif protocol == 2:
        data = value
    else:
        raise Rejected("unknown_protocol", "代际使用 1 或 2")
    return canonical(data).encode("utf-8")


def compile_for(base, layers, tags, protocol):
    value, matched = resolve(base, layers, tags)
    payload = encode(value, protocol)
    return value, matched, payload


def pack(payload):
    return {"body_b64": base64.b64encode(payload).decode("ascii"), "sha256": digest(payload)}
