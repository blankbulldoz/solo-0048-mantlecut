import base64
import hashlib
import struct

from .documents import canonical
from .errors import Rejected
from .rules import resolve

PATCH_MAGIC = b"MC1"
PATCH_HEADER = len(PATCH_MAGIC) + 12


def digest(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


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


def patch(basis: bytes, target: bytes) -> bytes:
    """构建以 basis 为底本、可还原 target 的最小前后缀差量。"""
    limit = min(len(basis), len(target))
    prefix = 0
    while prefix < limit and basis[prefix] == target[prefix]:
        prefix += 1
    suffix = 0
    while suffix < limit - prefix and basis[-1 - suffix] == target[-1 - suffix]:
        suffix += 1
    if prefix >= len(target):
        middle = b""
    else:
        middle = target[prefix:len(target) - suffix]
    return PATCH_MAGIC + struct.pack(">III", len(target), prefix, suffix) + middle


def apply(basis: bytes, patch_body: bytes) -> bytes:
    """用本地底本还原差量；结构、边界或底本长度不符时拒绝。"""
    if not patch_body.startswith(PATCH_MAGIC) or len(patch_body) < PATCH_HEADER:
        raise Rejected("invalid_delta", "差量缺少可识别的头")
    total, prefix, suffix = struct.unpack(">III", patch_body[len(PATCH_MAGIC):PATCH_HEADER])
    middle = patch_body[PATCH_HEADER:]
    if prefix + suffix + len(middle) != total or prefix + suffix > len(basis):
        raise Rejected("invalid_delta", "差量边界与目标长度不符")
    if total > 1024 * 1024:
        raise Rejected("invalid_delta", "差量目标超出制品上限")
    return basis[:prefix] + middle + (basis[len(basis) - suffix:] if suffix else b"")
