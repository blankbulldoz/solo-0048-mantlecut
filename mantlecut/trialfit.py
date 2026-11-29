"""站群样本试配：正式接入前用同一组样本对比两份草稿。

新机房的实际代理名单上线当天才可得，此前只有各站的标签组合与协议代际
汇总样本。试配入口对同一配置线的两个版本逐站群合成并按样本协议编码，
定位仅在某些标签组合出现时触发的兼容问题。样本未覆盖的叠层及其两两
交集记入证据边界，与已观测不兼容的站群分开呈现。试配只读，不改写状态。
"""

from . import contract, revisions, rules, selectors, wire
from .errors import Rejected
from .inputs import identifier, integer, labels

MAX_SAMPLES = 128


def _sample(item, index):
    if not isinstance(item, dict) or set(item) != {"group", "stations", "tags", "wire"}:
        raise Rejected("invalid_sample", f"第 {index + 1} 条样本应包含 group、stations、tags、wire")
    return {
        "group": identifier(item["group"], "站群名"),
        "stations": integer(item["stations"], 1, 2**31 - 1, "站群规模"),
        "tags": labels(item["tags"]),
        "wire": integer(item["wire"], 1, 2, "协议代际"),
    }


def _samples(value):
    if not isinstance(value, list) or not 1 <= len(value) <= MAX_SAMPLES:
        raise Rejected("invalid_samples", f"站群样本使用 1 至 {MAX_SAMPLES} 条的 JSON 数组")
    samples = [_sample(item, index) for index, item in enumerate(value)]
    if len({sample["group"] for sample in samples}) != len(samples):
        raise Rejected("duplicate_group", "站群样本的组名须唯一")
    return samples


def _drafts(db, slug, value):
    if not isinstance(value, list) or len(value) != 2:
        raise Rejected("invalid_drafts", "试配需要两个不同版本的版本号")
    numbers = [integer(item, 1, 2**63 - 1, "版本号") for item in value]
    if numbers[0] == numbers[1]:
        raise Rejected("invalid_drafts", "试配需要两个不同版本的版本号")
    return [revisions.get(db, slug, number) for number in numbers]


def _evaluate(base, layers, tags, protocol):
    merged, matched = rules.merge(base, layers, tags)
    try:
        contract.enforce(merged)
    except Rejected as exc:
        merged.setdefault("compression", "off")
        return {"compatible": False, "stage": "resolve", "error": exc.code, "message": str(exc),
                "matched": matched, "effective": merged}
    merged.setdefault("compression", "off")
    try:
        payload = wire.encode(merged, protocol)
    except Rejected as exc:
        return {"compatible": False, "stage": "encode", "error": exc.code, "message": str(exc),
                "matched": matched, "effective": merged}
    return {"compatible": True, "matched": matched, "effective": merged, "sha256": wire.digest(payload)}


def _verdict(first, second):
    if first["compatible"] and second["compatible"]:
        return "aligned" if first["sha256"] == second["sha256"] else "diverged"
    if not first["compatible"] and not second["compatible"]:
        return "both_fail"
    return "first_fails" if not first["compatible"] else "second_fails"


def _layer_reports(draft, samples, outcomes):
    reports = []
    for layer in draft["layers"]:
        hits = []
        intersections = {}
        for sample, outcome in zip(samples, outcomes):
            if layer["id"] not in outcome["matched"]:
                continue
            others = [item for item in outcome["matched"] if item != layer["id"]]
            for other in others:
                intersections.setdefault(other, []).append(sample["group"])
            hit = {"group": sample["group"], "stations": sample["stations"],
                   "compatible": outcome["compatible"], "with": others}
            if not outcome["compatible"]:
                hit["error"] = outcome["error"]
            hits.append(hit)
        reports.append({
            "draft": draft["id"], "layer": layer["id"], "priority": layer["priority"],
            "when": layer["when"], "patch": layer["patch"],
            "coverage": "observed" if hits else "unobserved",
            "hits": hits,
            "incompatible": [hit["group"] for hit in hits if not hit["compatible"]],
            "intersections": [{"layer": other, "groups": groups} for other, groups in sorted(intersections.items())],
        })
    return reports


def _boundary(drafts, samples, outcomes_by_draft):
    referenced = {}
    for draft in drafts:
        for layer in draft["layers"]:
            for key, value in layer["when"].items():
                referenced.setdefault(key, set()).add(value)
    keys = {}
    for key in sorted(referenced):
        observed = sorted({sample["tags"][key] for sample in samples if key in sample["tags"]})
        keys[key] = {
            "referenced": sorted(referenced[key]),
            "observed": observed,
            "unobserved": [value for value in sorted(referenced[key]) if value not in observed],
        }
    ignored = sorted({key for sample in samples for key in sample["tags"]} - set(referenced))
    unjudged = []
    disjoint = []
    signatures = []
    for draft, outcomes in zip(drafts, outcomes_by_draft):
        fired = {layer["id"]: 0 for layer in draft["layers"]}
        matched_sets = set()
        for outcome in outcomes:
            matched_sets.add(tuple(outcome["matched"]))
            for layer_id in outcome["matched"]:
                fired[layer_id] += 1
        signatures.append({"draft": draft["id"], "matched_sets": [list(item) for item in sorted(matched_sets)]})
        for layer in draft["layers"]:
            if not fired[layer["id"]]:
                unjudged.append({"kind": "layer", "draft": draft["id"], "layers": [layer["id"]],
                                 "combination": layer["when"], "reason": "没有样本命中该叠层，补丁效果未观测"})
        layers = draft["layers"]
        for first in range(len(layers)):
            for second in range(first + 1, len(layers)):
                one, two = layers[first], layers[second]
                shared = set(one["when"]) & set(two["when"])
                if any(one["when"][key] != two["when"][key] for key in shared):
                    disjoint.append({"draft": draft["id"], "layers": [one["id"], two["id"]]})
                    continue
                if not fired[one["id"]] or not fired[two["id"]]:
                    continue
                union = {**one["when"], **two["when"]}
                if not any(selectors.matches(union, sample["tags"]) for sample in samples):
                    unjudged.append({"kind": "intersection", "draft": draft["id"], "layers": [one["id"], two["id"]],
                                     "combination": union, "reason": "两层各自有样本命中，但从未同时出现，交集效果未观测"})
    return {"keys": keys, "ignored_keys": ignored, "unjudged": unjudged,
            "disjoint_pairs": disjoint, "observed_signatures": signatures}


def compare(db, slug, data):
    drafts = _drafts(db, slug, data.get("drafts"))
    samples = _samples(data.get("samples"))
    outcomes_by_draft = [
        [_evaluate(draft["base"], draft["layers"], sample["tags"], sample["wire"]) for sample in samples]
        for draft in drafts
    ]
    verdicts = {"aligned": 0, "diverged": 0, "first_fails": 0, "second_fails": 0, "both_fail": 0}
    groups = []
    for index, sample in enumerate(samples):
        results = [outcomes_by_draft[0][index], outcomes_by_draft[1][index]]
        verdict = _verdict(*results)
        verdicts[verdict] += 1
        groups.append(dict(sample, results=results, verdict=verdict))
    boundary = _boundary(drafts, samples, outcomes_by_draft)
    summary = {
        "groups": len(samples),
        "stations": sum(sample["stations"] for sample in samples),
        "verdicts": verdicts,
        "observed_incompatible": [
            {"draft": draft["id"],
             "groups": [sample["group"] for sample, outcome in zip(samples, outcomes) if not outcome["compatible"]]}
            for draft, outcomes in zip(drafts, outcomes_by_draft)
        ],
        "unjudged_combinations": len(boundary["unjudged"]),
    }
    return {
        "channel": slug,
        "drafts": [{"id": draft["id"], "title": draft["title"],
                    "state": "sealed" if draft["signature"] else "draft"} for draft in drafts],
        "groups": groups,
        "layer_reports": [report for index, draft in enumerate(drafts)
                          for report in _layer_reports(draft, samples, outcomes_by_draft[index])],
        "boundary": boundary,
        "summary": summary,
    }
