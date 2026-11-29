"""端能力：规范化、快照与按有效配置判定可用性。"""

from .errors import Rejected
from .inputs import integer

MODES = ("off", "gzip")
MAX_BURST = 16384


def _compression(raw, protocol):
    if raw is None:
        return ["off"] if protocol == 1 else list(MODES)
    if not isinstance(raw, list) or not raw or len(raw) > len(MODES):
        raise Rejected("invalid_capabilities", "compression 使用非空且不重复的 off/gzip 列表")
    if any(not isinstance(item, str) or item not in MODES for item in raw) or len(set(raw)) != len(raw):
        raise Rejected("invalid_capabilities", "compression 使用非空且不重复的 off/gzip 列表")
    if "off" not in raw:
        raise Rejected("invalid_capabilities", "端能力必须接受 off 压缩")
    if protocol == 1 and "gzip" in raw:
        raise Rejected("capability_protocol_conflict", "代际 1 无法表达 gzip，不能声明该能力")
    return [mode for mode in MODES if mode in raw]


def normalize(raw, protocol):
    if raw is None:
        raw = {}
    if not isinstance(raw, dict) or set(raw) - {"compression", "max_burst"}:
        raise Rejected("invalid_capabilities", "能力对象只包含 compression 与 max_burst")
    return {
        "compression": _compression(raw.get("compression"), protocol),
        "max_burst": integer(raw.get("max_burst", MAX_BURST), 1, MAX_BURST, "可接受批量上限"),
    }


def check(value, caps):
    mode = value.get("compression", "off")
    if mode not in caps["compression"]:
        raise Rejected("compression_unsupported", f"端未报告 {mode} 压缩能力")
    if value["burst"] > caps["max_burst"]:
        raise Rejected("burst_over_capability", f"批量上限 {value['burst']} 超过端可接受 {caps['max_burst']}")
