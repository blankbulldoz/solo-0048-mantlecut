"""规格参照实现：只依据 PROJECT_SPEC.md 的文字约定，不导入任何产品代码。

与样本里的字面值、产品入口形成三方对照，任何两方分歧都会落成最小失败说明。
"""

import json


class RefError(Exception):
    """参照实现判定的不兼容，code 与产品错误码同名以便对照。"""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


def synthesize(base, layers, tags):
    """按规格合成有效配置。

    规格依据：标签条件全部相等才算命中；按优先序从低到高应用；最后一次
    赋值覆盖前值；null 删除可选字段；窗口须为采集间隔的整数倍；批量不得
    超过在途上限；缺失的压缩属性采用关闭语义。
    """
    effective = dict(base)
    matched = []
    for layer in sorted(layers, key=lambda item: item["priority"]):
        if all(tags.get(key) == value for key, value in layer["when"].items()):
            matched.append(layer["id"])
            for field, replacement in layer["patch"].items():
                if replacement is None:
                    effective.pop(field, None)
                else:
                    effective[field] = replacement
    if effective["flush_ms"] % effective["poll_ms"]:
        raise RefError("unaligned_window")
    if effective["burst"] > effective["inflight"]:
        raise RefError("batch_exceeds_inflight")
    effective.setdefault("compression", "off")
    return effective, matched


def encode(effective, generation):
    """按规格编码协议字节。

    规格依据：代际 1 以整数秒下发且只能表达关闭压缩的配置；代际 2 保留
    毫秒和压缩字段；序列化为确定的 UTF-8 字节（键排序、最紧分隔符）。
    """
    if generation == 1:
        if effective["compression"] != "off":
            raise RefError("legacy_compression")
        if effective["poll_ms"] % 1000 or effective["flush_ms"] % 1000:
            raise RefError("legacy_precision")
        data = {key: value for key, value in effective.items()
                if key not in {"poll_ms", "flush_ms", "compression"}}
        data.update(poll_s=effective["poll_ms"] // 1000, flush_s=effective["flush_ms"] // 1000)
    elif generation == 2:
        data = effective
    else:
        raise RefError("unknown_protocol")
    return json.dumps(data, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False).encode("utf-8")


def run(base, layers, tags, generation):
    """参照一次完整的合成与编码，产出与各验证入口同形的结果。"""
    try:
        effective, matched = synthesize(base, layers, tags)
    except RefError as exc:
        return {"error": exc.code}
    outcome = {"matched": matched, "effective": effective}
    try:
        outcome["payload_text"] = encode(effective, generation).decode("utf-8")
    except RefError as exc:
        outcome["error"] = exc.code
    return outcome
