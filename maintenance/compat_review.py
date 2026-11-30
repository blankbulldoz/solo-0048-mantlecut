"""双代协议兼容评审：为候选配置生成可签发的版本兼容证据。

在仓库根目录运行：

    python3 -m maintenance.compat_review                  在临时种子实例上评审默认候选
    python3 -m maintenance.compat_review --state PATH     对真实状态库做只读评审
    python3 -m maintenance.compat_review --out PATH       把证据 JSON 写入文件
    python3 -m maintenance.compat_review --check PATH     复核已提交的证据是否与本次运行一致
    python3 -m maintenance.compat_review --require POLICY 指定政策（scoped/strict）不通过时退出码为 1

评审对照三类对象：已登记端（精确合成）、能提供标签的待接入端（按申报标签合成）、
只知道可能是旧代的站点（按代际 1 假设枚举叠层组合）。口径与记录格式见
maintenance/README.md。证据不含时间戳，同一实例模式下重跑结果应逐字节一致。
"""

import argparse
import itertools
import json
import sys
import tempfile
from pathlib import Path

from mantlecut import channels, revisions, rules, subscribers, wire
from mantlecut.documents import canonical, parse
from mantlecut.errors import Rejected
from mantlecut.inputs import identifier, labels
from mantlecut.seed import SLUG as SEED_SLUG
from mantlecut.seed import seed
from mantlecut.storage import Storage

EVIDENCE_VERSION = 1
ENUMERATION_LIMIT = 10
PROTOCOLS = (1, 2)

ROOT = Path(__file__).resolve().parent
DEFAULT_CANDIDATE = ROOT / "candidate.json"
DEFAULT_PENDING = ROOT / "pending_endpoints.json"


def load_json(path, label):
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        raise Rejected("input_missing", f"无法读取{label}：{exc}") from exc
    try:
        return parse(text)
    except Rejected as exc:
        raise Rejected("input_invalid", f"{label}不是有效 JSON：{exc}") from exc


def load_candidate(path):
    data = load_json(path, "候选定义")
    if not isinstance(data, dict):
        raise Rejected("input_invalid", "候选定义应是 JSON 对象")
    for field in ("id", "title", "line", "base", "layers"):
        if field not in data:
            raise Rejected("input_invalid", f"候选定义缺少字段 {field}")
    identifier(data["line"], "配置线 ID")
    base, layers = rules.normalize(data["base"], data["layers"])
    return {**data, "base": base, "layers": layers}


def load_pending(path):
    data = load_json(path, "待接入端清单")
    if not isinstance(data, dict) or not isinstance(data.get("endpoints"), list):
        raise Rejected("input_invalid", "待接入端清单应包含 endpoints 数组")
    data.setdefault("unknown_legacy_sites", [])
    for item in data["endpoints"] + data["unknown_legacy_sites"]:
        if not isinstance(item, dict):
            raise Rejected("input_invalid", "待接入端清单的条目应是 JSON 对象")
    for site in data["unknown_legacy_sites"]:
        if not isinstance(site.get("label"), str) or not site["label"].strip():
            raise Rejected("input_invalid", "可能旧代站点需要非空的 label")
    return data


def content_digest(base, layers):
    return wire.digest(canonical({"base": base, "layers": layers}).encode("utf-8"))


def expressibility(value, protocol):
    try:
        payload = wire.encode(value, protocol)
    except Rejected as exc:
        return {"ok": False, "error": exc.code, "message": str(exc)}
    return {"ok": True, "sha256": wire.digest(payload)}


def stable_revision(db, slug):
    row = db.execute(
        """SELECT r.id AS release, v.id AS revision, v.base, v.layers
           FROM channels c
           JOIN releases r ON r.id = c.stable_release
           JOIN revisions v ON v.id = r.revision
           WHERE c.slug = ?""",
        (slug,),
    ).fetchone()
    if row is None:
        return None
    return {
        "release": row["release"],
        "revision": row["revision"],
        "base": json.loads(row["base"]),
        "layers": json.loads(row["layers"]),
    }


def registered_review(db, slug, base, layers):
    stable = stable_revision(db, slug)
    rows = []
    for endpoint in subscribers.list_subscribers(db, slug):
        row = {
            "node": endpoint["node"],
            "protocol": endpoint["wire"],
            "paused": endpoint["paused"],
            "tags": endpoint["tags"],
        }
        try:
            value, matched = rules.resolve(base, layers, endpoint["tags"])
        except Rejected as exc:
            rows.append({**row, "matched": None, "compatible": False, "error": exc.code, "message": str(exc)})
            continue
        candidate = expressibility(value, endpoint["wire"])
        row.update(matched=matched, compression=value.get("compression", "off"), compatible=candidate["ok"])
        if candidate["ok"]:
            row["candidate_sha256"] = candidate["sha256"]
        else:
            row.update(error=candidate["error"], message=candidate["message"])
        if stable is not None:
            old_value, _ = rules.resolve(stable["base"], stable["layers"], endpoint["tags"])
            current = expressibility(old_value, endpoint["wire"])
            row["stable_sha256"] = current.get("sha256")
            row["changed_vs_stable"] = not (
                current["ok"] and candidate["ok"] and current["sha256"] == candidate["sha256"]
            )
        rows.append(row)
    return stable, rows


def onboarding_condition(declared, results):
    ok = {protocol: result["ok"] for protocol, result in results.items()}
    if declared is not None:
        if ok[declared]:
            return f"可按声明的代际 {declared} 登记"
        return (
            f"声明代际 {declared} 无法表达候选有效值（{results[declared]['error']}），"
            "登记将被系统拒绝；须升级代理或调整标签后再登记"
        )
    if all(ok.values()):
        return "两种代际均可表达，登记无协议限制"
    if ok[2]:
        return "须以代际 2 登记；代际 1 代理不可接入本配置线"
    if ok[1]:
        return "仅代际 1 可表达；代际 2 端不可接入（异常，请复核候选）"
    return "两种代际均无法表达，候选配置本身需要修正"


def pending_review(base, layers, pending):
    rows = []
    for item in pending:
        node = identifier(item.get("node"), "待接入端 ID")
        tags = labels(item.get("tags"))
        declared = item.get("declared_protocol")
        if declared is not None and declared not in PROTOCOLS:
            raise Rejected("input_invalid", f"待接入端 {node} 的 declared_protocol 使用 1 或 2")
        row = {"node": node, "tags": tags, "declared_protocol": declared, "note": item.get("note", "")}
        try:
            value, matched = rules.resolve(base, layers, tags)
        except Rejected as exc:
            rows.append({**row, "matched": None, "expressible": {str(p): False for p in PROTOCOLS},
                         "errors": {str(p): exc.code for p in PROTOCOLS},
                         "onboarding": f"有效值无效（{exc.code}），候选配置本身需要修正"})
            continue
        results = {protocol: expressibility(value, protocol) for protocol in PROTOCOLS}
        row.update(
            matched=matched,
            compression=value.get("compression", "off"),
            expressible={str(protocol): result["ok"] for protocol, result in results.items()},
            errors={str(protocol): result["error"] for protocol, result in results.items() if not result["ok"]},
            onboarding=onboarding_condition(declared, results),
        )
        rows.append(row)
    return rows


def _field_envelope_risks(base, layers):
    risks = []
    compression = {base.get("compression", "off")}
    compression.update(
        "off" if layer["patch"]["compression"] is None else layer["patch"]["compression"]
        for layer in layers if "compression" in layer["patch"]
    )
    if compression - {"off"}:
        risks.append({"layers": "含压缩赋值的叠层", "error": "legacy_compression",
                      "message": "存在可把压缩置为 " + "、".join(sorted(compression - {"off"})) + " 的叠层"})
    for field in ("poll_ms", "flush_ms"):
        values = {base[field]}
        values.update(layer["patch"][field] for layer in layers if field in layer["patch"])
        if any(value % 1000 for value in values):
            risks.append({"layers": f"含 {field} 赋值的叠层", "error": "legacy_precision",
                          "message": f"{field} 存在非整秒取值"})
    return risks


def unknown_legacy_review(base, layers, declared_sites):
    report = {"assumed_protocol": 1, "layer_count": len(layers), "declared_sites": declared_sites}
    if len(layers) > ENUMERATION_LIMIT:
        risks = _field_envelope_risks(base, layers)
        report.update(
            enumeration=f"叠层超过 {ENUMERATION_LIMIT} 条，按字段保守估计",
            combinations_checked=None,
            risk_combinations=risks,
            invalid_combinations=[],
            legacy_safe=not risks,
        )
        return report
    risk, invalid = [], []
    checked = 0
    for size in range(len(layers) + 1):
        for combo in itertools.combinations(layers, size):
            checked += 1
            names = [layer["id"] for layer in combo]
            try:
                value = rules.merge(base, list(combo))
            except Rejected as exc:
                invalid.append({"layers": names, "error": exc.code, "message": str(exc)})
                continue
            result = expressibility(value, 1)
            if not result["ok"]:
                risk.append({"layers": names, "error": result["error"], "message": result["message"]})
    report.update(
        enumeration="全组合枚举（可达性的保守上界）",
        combinations_checked=checked,
        risk_combinations=risk,
        invalid_combinations=invalid,
        legacy_safe=not risk and not invalid,
    )
    return report


def system_crosscheck(db, now, slug, base, layers, title, write):
    revision = {"slug": slug, "base": base, "layers": layers}
    if write:
        draft = revisions.create(db, now, slug, title, base, layers)
        revision = revisions.get(db, slug, draft["id"])
    report = revisions.preflight(db, revision)
    result = {"preflight_checked": report["checked"], "preflight_failures": report["failures"]}
    if write and not report["failures"]:
        sealed = revisions.seal(db, now, slug, revision["id"], revision["generation"])
        result.update(sealed=True, revision=sealed["id"], signature=sealed["signature"])
    else:
        result["sealed"] = False
    return result


def minimal_combinations(combos):
    sets = [frozenset(combo["layers"]) for combo in combos]
    return [sorted(names) for names in sets if not any(other < names for other in sets)]


def evaluate_policies(slug, registered, pending, unknown):
    registered_bad = [row["node"] for row in registered if not row["compatible"]]
    pending_bad = [
        row["node"] for row in pending
        if row["declared_protocol"] is not None and not row["expressible"][str(row["declared_protocol"])]
    ]
    strict_reasons = []
    if registered_bad:
        strict_reasons.append("已登记端存在不兼容：" + "、".join(registered_bad))
    if pending_bad:
        strict_reasons.append("待接入端声明代际与候选不兼容：" + "、".join(pending_bad))
    if not unknown["legacy_safe"]:
        strict_reasons.append("未知旧代假设下存在不可表达的叠层组合")
    strict = {"pass": not strict_reasons, "reasons": strict_reasons or ["三类对象在全体旧端口径下均兼容"]}
    conditions = [f"{row['node']}：{row['onboarding']}" for row in pending]
    if not unknown["legacy_safe"]:
        minimal = minimal_combinations(unknown["risk_combinations"])
        if minimal:
            combos = "；".join("、".join(combo) for combo in minimal)
            conditions.append(f"未知站点登记前必须确认协议代际；确认代际 1 的站点不得命中叠层组合：{combos}")
        if unknown["invalid_combinations"]:
            combos = "；".join("、".join(combo["layers"]) for combo in unknown["invalid_combinations"])
            conditions.append(f"存在使有效值无效的叠层组合（{combos}），须先修正候选")
        if unknown["declared_sites"]:
            conditions.append("对申报的可能旧代站点完成代际普查或停用处置："
                              + "、".join(site["label"] for site in unknown["declared_sites"]))
    scoped = {
        "pass": not registered_bad,
        "scope": f"本声明覆盖 {slug} 线 {len(registered)} 个已登记端（含暂停端）及满足接入条件的待接入端；"
                 "未登记且代际未知的站点不在范围内，满足接入条件后方可登记",
        "conditions": conditions,
    }
    if registered_bad:
        scoped["blocked"] = "已登记端不兼容，系统封存预检将拒绝，任何政策下都不可发布：" + "、".join(registered_bad)
    return {"strict": strict, "scoped": scoped}


def build_evidence(candidate, pending_input, storage, write):
    slug = candidate["line"]
    with storage.transaction(write=write) as (db, now):
        channels.get(db, slug)
        stable, registered = registered_review(db, slug, candidate["base"], candidate["layers"])
        crosscheck = system_crosscheck(db, now, slug, candidate["base"], candidate["layers"],
                                       f"兼容评审 {candidate['id']}", write)
    pending = pending_review(candidate["base"], candidate["layers"], pending_input["endpoints"])
    unknown = unknown_legacy_review(candidate["base"], candidate["layers"], pending_input["unknown_legacy_sites"])
    policies = evaluate_policies(slug, registered, pending, unknown)
    preflight_bad = {failure["node"] for failure in crosscheck["preflight_failures"]}
    review_bad = {row["node"] for row in registered if not row["compatible"]}
    crosscheck["consistent_with_review"] = preflight_bad == review_bad
    digest = content_digest(candidate["base"], candidate["layers"])
    if crosscheck.get("signature") is not None:
        crosscheck["signature_matches_candidate"] = crosscheck["signature"] == digest
    return {
        "evidence_version": EVIDENCE_VERSION,
        "tool": "python3 -m maintenance.compat_review",
        "instance": "temp_seeded" if write else "state_readonly",
        "line": slug,
        "candidate": {
            "id": candidate["id"],
            "title": candidate["title"],
            "content_sha256": digest,
            "base": candidate["base"],
            "layers": candidate["layers"],
        },
        "current_stable": stable and {
            "release": stable["release"],
            "revision": stable["revision"],
            "content_sha256": content_digest(stable["base"], stable["layers"]),
        },
        "registered": registered,
        "pending": pending,
        "unknown_legacy": unknown,
        "system_crosscheck": crosscheck,
        "policies": policies,
    }


def summarize(evidence):
    registered = evidence["registered"]
    compatible = sum(1 for row in registered if row["compatible"])
    unknown = evidence["unknown_legacy"]
    lines = [
        f"候选 {evidence['candidate']['id']}（内容摘要 {evidence['candidate']['content_sha256'][:16]}…）",
        f"已登记端 {compatible}/{len(registered)} 兼容；待接入端 {len(evidence['pending'])} 个；"
        f"未知旧代假设 {'安全' if unknown['legacy_safe'] else '存在风险组合'}",
        f"政策评估：strict {'通过' if evidence['policies']['strict']['pass'] else '不通过'}；"
        f"scoped {'通过' if evidence['policies']['scoped']['pass'] else '不通过'}",
        f"系统交叉核对：预检 {evidence['system_crosscheck']['preflight_checked']} 端、"
        f"失败 {len(evidence['system_crosscheck']['preflight_failures'])} 端、"
        f"与独立分析{'一致' if evidence['system_crosscheck']['consistent_with_review'] else '不一致'}",
    ]
    return "\n".join(lines)


def run(candidate_path, pending_path, state_path):
    candidate = load_candidate(candidate_path)
    pending_input = load_pending(pending_path)
    if state_path:
        if not Path(state_path).is_file():
            raise Rejected("input_missing", f"状态库不存在：{state_path}")
        return build_evidence(candidate, pending_input, Storage(Path(state_path)), write=False)
    if candidate["line"] != SEED_SLUG:
        raise Rejected("input_invalid", f"临时实例只提供配置线 {SEED_SLUG}；评审 {candidate['line']} 请使用 --state")
    with tempfile.TemporaryDirectory(prefix="mantlecut-review-") as directory:
        storage = Storage(Path(directory) / "state.sqlite3")
        seed(storage)
        return build_evidence(candidate, pending_input, storage, write=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--candidate", default=str(DEFAULT_CANDIDATE), help="候选定义 JSON")
    parser.add_argument("--pending", default=str(DEFAULT_PENDING), help="待接入端清单 JSON")
    parser.add_argument("--state", help="真实状态库路径（只读）；缺省使用临时种子实例")
    parser.add_argument("--out", help="证据 JSON 输出路径；缺省打印到标准输出")
    parser.add_argument("--check", help="复核既有证据文件与本次运行是否逐字节一致")
    parser.add_argument("--require", choices=("scoped", "strict"), help="指定政策不通过时退出码为 1")
    args = parser.parse_args(argv)
    try:
        evidence = run(args.candidate, args.pending, args.state)
    except Rejected as exc:
        print(f"评审输入无效：{exc}", file=sys.stderr)
        return 2
    text = json.dumps(evidence, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    if args.check:
        try:
            previous = Path(args.check).read_text(encoding="utf-8")
        except OSError as exc:
            print(f"无法读取既有证据：{exc}", file=sys.stderr)
            return 2
        if previous == text:
            print(f"证据复核一致：{args.check}")
            return 0
        print(f"证据复核不一致：{args.check} 与本次运行存在差异，请更新评审记录", file=sys.stderr)
        return 1
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
        print(f"证据已写入 {args.out}", file=sys.stderr)
    else:
        print(text, end="")
    print(summarize(evidence), file=sys.stderr)
    if args.require and not evidence["policies"][args.require]["pass"]:
        print(f"政策 {args.require} 未通过", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
