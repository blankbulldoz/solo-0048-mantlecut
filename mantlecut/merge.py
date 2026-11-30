"""草稿三方合并。

以提交方打开草稿时的快照为共同祖先，对比当前草稿和提交内容：
不同叠层或不同字段的改动自动合流；同一位置的不同赋值标记为结构冲突；
合流文档无法通过形状或有效配置检查时，报告需要人工处理的语义冲突。
"""

from . import rules
from .errors import Rejected

MISSING = object()


def _conflict(kind, scope, message, *, base=None, current=None, incoming=None):
    item = {"kind": kind, "scope": scope, "message": message}
    for key, value in (("base", base), ("current", current), ("incoming", incoming)):
        if value is not MISSING:
            item[key] = value
    return item


def _merge_field(scope, key, base, current, incoming, conflicts):
    old = base.get(key, MISSING)
    theirs = incoming.get(key, MISSING)
    ours = current.get(key, MISSING)
    if theirs == old:
        return ours if ours is not MISSING else MISSING
    if ours == old:
        return theirs
    if ours == theirs:
        return theirs
    conflicts.append(_conflict(
        "field", f"{scope}.{key}", "两位运维修改了同一字段",
        base=old, current=ours, incoming=theirs,
    ))
    return ours


def _merge_mapping(scope, old, ours, theirs, conflicts):
    merged = {}
    for key in sorted(set(old) | set(ours) | set(theirs)):
        value = _merge_field(scope, key, old, ours, theirs, conflicts)
        if value is not MISSING:
            merged[key] = value
    return merged


def _merge_layer(scope, old, ours, theirs, conflicts):
    layer = {"id": old["id"]}
    for key in ("priority", "when", "patch"):
        if key in ("when", "patch"):
            value = _merge_mapping(
                f"{scope}.{key}", old.get(key, {}), ours.get(key, {}), theirs.get(key, {}), conflicts,
            )
            if not value:
                value = MISSING
        else:
            value = _merge_field(scope, key, old, ours, theirs, conflicts)
        if value is not MISSING:
            layer[key] = value
    return layer


def _merge_layers(base, current, incoming, conflicts):
    base_by_id = {layer["id"]: layer for layer in base}
    current_by_id = {layer["id"]: layer for layer in current}
    incoming_by_id = {layer["id"]: layer for layer in incoming}
    merged = {}
    for layer_id in sorted(set(base_by_id) | set(current_by_id) | set(incoming_by_id)):
        old = base_by_id.get(layer_id, MISSING)
        ours = current_by_id.get(layer_id, MISSING)
        theirs = incoming_by_id.get(layer_id, MISSING)
        scope = f"layers.{layer_id}"
        if old is MISSING:
            if ours is MISSING:
                merged[layer_id] = theirs
            elif theirs is MISSING or ours == theirs:
                merged[layer_id] = ours
            else:
                conflicts.append(_conflict("layer_add", scope, "两位运维新增了同名叠层但内容不同",
                                           current=ours, incoming=theirs))
            continue
        if theirs is MISSING:
            if ours is MISSING:
                continue
            if ours == old:
                continue
            merged[layer_id] = ours
            continue
        if ours is MISSING:
            if theirs == old:
                continue
            merged[layer_id] = theirs
            continue
        if theirs == old:
            merged[layer_id] = ours
            continue
        if ours == old:
            merged[layer_id] = theirs
            continue
        if ours == theirs:
            merged[layer_id] = theirs
            continue
        merged[layer_id] = _merge_layer(scope, old, ours, theirs, conflicts)
    return list(merged.values())


def _structural(base, current, incoming):
    conflicts = []
    merged_base = {}
    for key in sorted(set(base["base"]) | set(current["base"]) | set(incoming["base"])):
        value = _merge_field(
            "base", key,
            base["base"] if key in base["base"] else {},
            current["base"] if key in current["base"] else {},
            incoming["base"] if key in incoming["base"] else {},
            conflicts,
        )
        if value is not MISSING:
            merged_base[key] = value
    merged_layers = _merge_layers(base["layers"], current["layers"], incoming["layers"], conflicts)
    return merged_base, merged_layers, conflicts


def _semantic_failures(report):
    return [{"node": item["node"], "error": item["error"], "message": item["message"]} for item in report["failures"]]


def three_way(db, revision, base_snapshot, current, incoming, preflight):
    """返回 (合并结果, 报告)。报告含 conflicts、introduced 和 outcome。"""
    merged_base, merged_layers, conflicts = _structural(
        {"base": base_snapshot["base"], "layers": base_snapshot["layers"]},
        {"base": current["base"], "layers": current["layers"]},
        {"base": incoming["base"], "layers": incoming["layers"]},
    )
    if incoming["title"] != base_snapshot["title"] and current["title"] != base_snapshot["title"] \
            and incoming["title"] != current["title"]:
        conflicts.append(_conflict(
            "field", "title", "两位运维修改了版本标题",
            base=base_snapshot["title"], current=current["title"], incoming=incoming["title"],
        ))
    merged = {"base": merged_base, "layers": merged_layers}
    normalized_error = None
    try:
        normalized_base, normalized_layers = rules.normalize(merged_base, merged_layers)
    except Rejected as exc:
        normalized_error = {"node": None, "error": exc.code, "message": str(exc)}
    else:
        merged = {"base": normalized_base, "layers": normalized_layers}
    incoming_error = None
    try:
        rules.normalize(incoming["base"], incoming["layers"])
    except Rejected as exc:
        incoming_error = {"node": None, "error": exc.code, "message": str(exc)}
    current_failures = _semantic_failures(preflight(db, revision))
    introduced = []
    if normalized_error is not None:
        if normalized_error not in current_failures:
            introduced.append(normalized_error)
    else:
        merged_failures = _semantic_failures(preflight(db, dict(revision, base=merged["base"], layers=merged["layers"])))
        introduced = [item for item in merged_failures if item not in current_failures]
    if incoming_error is not None and incoming_error not in current_failures:
        introduced.append(incoming_error)
    seen = set()
    introduced = [item for item in introduced if not (item["error"], item["node"]) in seen
                  and not seen.add((item["error"], item["node"]))]
    for item in introduced:
        conflicts.append(_conflict(
            "semantic", item["node"] or "基底",
            f"合流后有效配置违反约束：{item['message']}", **{"incoming": item},
        ))
    report = {
        "base_generation": base_snapshot["generation"],
        "current_generation": current["generation"],
        "conflicts": conflicts,
        "introduced": introduced,
        "outcome": "conflict" if conflicts else "merged",
    }
    if incoming["title"] == base_snapshot["title"]:
        merged["title"] = current["title"]
    elif current["title"] == base_snapshot["title"]:
        merged["title"] = incoming["title"]
    else:
        merged["title"] = current["title"]
    return merged, report
