"""诊断引擎：用同一份简讯 + 取证包做一轮诊断。

三条相互独立的判断轴：

1. ``hash_attribution`` —— 包摘要 H 能把字节内容认到哪一轮？
   摘要只绑定确定字节的 SHA-256；若同一旧端两轮发布合成出相同字节，
   H 在字节层就无法区分轮次。
2. ``chain`` —— 若找回了带 ``seq`` 的回执/领取链，能否把包认到具体一轮？
   seq → offers.release/revision → receipts(seq,sha256) → events 全部复算一致
   时，即使两轮字节相同也能唯一认轮。
3. ``candidates`` —— 值班记录里“预览看到的新值”对应的候选叠层，
   对该旧端到底能不能生成字节（封存/下发）？这是纯合成与协议可表达性问题，
   与取件链路无关。

最后 ``routing`` 把两条线交给正确的人：取件链核查 vs 改稿人。
"""

from __future__ import annotations

import base64
import hashlib
from typing import Any

from mantlecut import rules, wire
from mantlecut.errors import Rejected

from . import case

# 交接对象标识
PICKUP = "pickup"   # 取件 / 领取回执链调查
EDITOR = "editor"   # 改稿人 / 配置草稿与叠层作者


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def evaluate_for_node(base: dict, layers: list, tags: dict, protocol: int) -> dict[str, Any]:
    """用真实管线合成并编码一个候选，返回可入报告的判定。"""
    try:
        value, matched, payload = wire.compile_for(base, layers, tags, protocol)
        return {
            "compatible": True,
            "generatable": True,
            "effective": value,
            "matched": matched,
            "sha256": wire.digest(payload),
            "payload_b64": _b64(payload),
            "payload_text": payload.decode("utf-8"),
        }
    except Rejected as exc:
        try:
            value, matched = rules.resolve(base, layers, tags)
        except Rejected:
            value, matched = None, []
        return {
            "compatible": False,
            "generatable": False,
            "error": exc.code,
            "message": str(exc),
            "effective": value,
            "matched": matched,
        }


def _index(bundle: dict) -> dict:
    nodes = {n["node"]: n for n in bundle["nodes"]}
    revisions = {r["id"]: r for r in bundle["revisions"]}
    releases = {r["id"]: r for r in bundle["releases"]}
    offers_by_node_seq = {(o["node"], o["seq"]): o for o in bundle["offers"]}
    receipts_by_seq = {r["seq"]: r for r in bundle["receipts"]}
    events_by_id = {e["id"]: e for e in bundle["events"]}
    return nodes, revisions, releases, offers_by_node_seq, receipts_by_seq, events_by_id


def round_catalog(bundle: dict, node: str) -> list[dict]:
    """枚举该端在每一轮发布下的确定制品与留存的领取/回执证据。"""
    nodes, revisions, releases, offers_ns, receipts_seq, _events = _index(bundle)
    subscriber = nodes[node]
    tags = subscriber["tags"]
    protocol = subscriber["wire"]
    catalog = []
    for release in sorted(bundle["releases"], key=lambda r: r["id"]):
        revision = revisions[release["revision"]]
        evaluation = evaluate_for_node(revision["base"], revision["layers"], tags, protocol)
        node_offers = [
            dict(o) for o in bundle["offers"]
            if o["node"] == node and o["release"] == release["id"]
        ]
        node_offers.sort(key=lambda o: o["seq"])
        offer_records = []
        for offer in node_offers:
            receipt = receipts_seq.get(offer["seq"])
            offer_events = [
                {"id": e["id"], "kind": e["kind"], "at_ms": e["at_ms"], "detail": e["detail"]}
                for e in bundle["events"]
                if e["detail"].get("seq") == offer["seq"] and e["slug"] == bundle["channel"]["slug"]
            ]
            offer_records.append({
                "seq": offer["seq"],
                "sha256": offer["sha256"],
                "state": offer["state"],
                "issued_ms": offer["issued_ms"],
                "expires_ms": offer["expires_ms"],
                "payload_matches_recompute": evaluation.get("sha256") == offer["sha256"],
                "receipt": None if receipt is None else {
                    "seq": receipt["seq"], "sha256": receipt["sha256"],
                    "result": receipt["result"], "reason": receipt.get("reason"),
                    "received_ms": receipt["received_ms"],
                    "digest_matches_offer": receipt["sha256"] == offer["sha256"],
                },
                "events": offer_events,
            })
        catalog.append({
            "release_id": release["id"],
            "revision_id": revision["id"],
            "revision_title": revision["title"],
            "release_stage": release["stage"],
            "fraction": release["fraction"],
            "started_ms": release["started_ms"],
            "sealed_signature": revision.get("signature"),
            "synthesis": {
                "compatible": evaluation["compatible"],
                "sha256": evaluation.get("sha256"),
                "payload_text": evaluation.get("payload_text"),
                "effective": evaluation.get("effective"),
                "matched": evaluation.get("matched"),
                "error": evaluation.get("error"),
                "message": evaluation.get("message"),
            },
            "offers": offer_records,
        })
    return catalog


def _candidate_analysis(bundle: dict, brief_node: str) -> list[dict]:
    """对取证包内登记的候选逐个做全端可生成性 + 独占组合证明。"""
    results = []
    for candidate in bundle.get("candidates", []):
        base = candidate["base"]
        layers = candidate["layers"]
        per_node = []
        combo_signatures = {}
        for node in bundle["nodes"]:
            ev = evaluate_for_node(base, layers, node["tags"], node["wire"])
            per_node.append({
                "node": node["node"], "wire": node["wire"], "tags": node["tags"],
                **{k: v for k, v in ev.items() if k != "payload_b64"},
            })
            combo_signatures[node["node"]] = ev.get("matched", [])
        target_sig = combo_signatures.get(brief_node, [])
        same_combo = [n for n, sig in combo_signatures.items() if sig == target_sig]
        # 候选中“引入新值”的叠层（patch 含 compression 或改变关键字段）
        new_value_layers = [
            layer["id"] for layer in layers
            if any(k in layer["patch"] for k in ("compression", "poll_ms", "flush_ms"))
        ]
        target_eval = next(n for n in per_node if n["node"] == brief_node)
        results.append({
            "key": candidate["key"],
            "title": candidate["title"],
            "revision_id": candidate.get("revision_id"),
            "base": base,
            "layers": layers,
            "target_node": brief_node,
            "target_evaluation": target_eval,
            "all_nodes": per_node,
            "exclusive_combo": {
                "matched_layers_on_target": target_sig,
                "new_value_layers": new_value_layers,
                "nodes_with_identical_combo": same_combo,
                "unique_to_target": same_combo == [brief_node],
            },
            "seal_attempt": candidate.get("seal_attempt"),
            "seal_result": candidate.get("seal_result"),
        })
    return results


def _verify_chain(bundle: dict, brief: dict, seq: int) -> dict:
    """用找回的 seq 走一遍完整绑定校验，返回认轮结论。"""
    slug = brief["channel_slug"]
    node = brief["node"]
    h = brief["receipt_summary"]["sha256"]
    nodes, revisions, releases, offers_ns, receipts_seq, _events = _index(bundle)
    checks = []

    def add(name: str, ok: bool, detail: str):
        checks.append({"check": name, "ok": bool(ok), "detail": detail})

    offer = offers_ns.get((node, seq))
    add("offer_exists_for_node_seq", offer is not None,
        f"offers 中存在 {node} seq={seq}" if offer else f"未找到 {node} seq={seq} 的领取件")
    if offer is None:
        return {"verdict": "chain_broken", "seq": seq, "checks": checks, "attribution": None}

    add("offer_digest_matches_brief", offer["sha256"] == h,
        f"offer.sha256={offer['sha256']}，简讯摘要={h}")
    receipt = receipts_seq.get(seq)
    add("receipt_exists_for_seq", receipt is not None,
        f"receipts 中存在 seq={seq} 终态回执" if receipt else f"receipts 无 seq={seq}")
    if receipt:
        add("receipt_digest_binds_summary", receipt["sha256"] == h == offer["sha256"],
            f"receipt.sha256={receipt['sha256']}，与 offer/简讯三方一致")
        add("receipt_is_applied", receipt["result"] == "applied",
            f"回执结果={receipt['result']}")

    release = releases.get(offer["release"])
    add("offer_binds_release", release is not None,
        f"offer.release={offer['release']} → releases.id")
    revision = revisions.get(release["revision"]) if release else None
    add("release_binds_sealed_revision", revision is not None and revision.get("signature"),
        f"release={release['id']} 绑定封存版 revision={release['revision']}（signature={revision['signature'][:16]}…）"
        if release and revision else "发布未绑定封存版本")

    recomputed = None
    if revision and node in nodes:
        ev = evaluate_for_node(revision["base"], revision["layers"], nodes[node]["tags"], nodes[node]["wire"])
        recomputed = ev.get("sha256")
        add("recompute_bytes_matches", recomputed == h == offer["sha256"],
            f"按封存版 {revision['id']} 与端标签重新合成的摘要={recomputed}")

    event_kinds = {
        e["kind"]: e for e in bundle["events"]
        if e["detail"].get("seq") == seq and e["slug"] == slug
    }
    issued = event_kinds.get("offer_issued")
    recorded = event_kinds.get("receipt_recorded")
    add("audit_offer_issued", bool(issued) and issued["detail"].get("release") == offer["release"],
        f"事件 {issued['id'] if issued else '-'} offer_issued 绑定 release={offer['release']}"
        if issued else "审计流缺少 offer_issued")
    add("audit_receipt_recorded", bool(recorded) and recorded["detail"].get("release") == offer["release"],
        f"事件 {recorded['id'] if recorded else '-'} receipt_recorded 绑定 release={offer['release']}"
        if recorded else "审计流缺少 receipt_recorded")

    ok = all(c["ok"] for c in checks)
    attribution = None
    if ok and release and revision:
        attribution = {
            "node": node,
            "seq": seq,
            "release_id": release["id"],
            "revision_id": revision["id"],
            "revision_title": revision["title"],
            "release_stage": release["stage"],
            "offer_state": offer["state"],
            "receipt_result": receipt["result"] if receipt else None,
            "event_ids": [e["id"] for e in sorted(
                (e for e in bundle["events"] if e["detail"].get("seq") == seq),
                key=lambda e: e["id"])],
        }
    return {
        "verdict": "specific_round" if ok else "chain_broken",
        "seq": seq,
        "checks": checks,
        "attribution": attribution,
    }


def _routing(brief: dict, report: dict) -> dict:
    h = brief["receipt_summary"]["sha256"]
    ha = report["hash_attribution"]
    chain = report["chain"]
    candidates = report["candidates"]
    blocked = next((c for c in candidates if c["key"] == "candidate-blocked"), None)
    repaired = next((c for c in candidates if c["key"] == "candidate-repaired"), None)

    items = []

    # 问题一：包摘要属于哪一轮？
    if chain["verdict"] == "specific_round":
        attr = chain["attribution"]
        q1_owner = PICKUP
        q1_basis = [
            f"找回的 seq={attr['seq']} 经三方复算与审计校验，唯一绑定 release #{attr['release_id']}（封存版 #{attr['revision_id']}《{attr['revision_title']}》）",
            "两轮同字节并未阻碍认轮：seq 是字节之外的绑定键",
        ]
        q1_actions = [
            "取件调查侧归档该 seq 的代理本机日志/原始回单，确认应用的就是该轮制品",
            "追查回单导出为何丢失 seq 绑定（导出表/迁移口径），修正摘要留存格式",
            "无需因“新旧值”问题改动该轮发布内容：该轮对旧端的字节本就不含候选新值",
        ]
        q1_needed = ["（已齐全）seq、offers/receipts 持久行、events 审计链"]
    elif ha["verdict"] == "ambiguous_round":
        rounds = "、".join(f"R{r['release_id']}(rev#{r['revision_id']})" for r in ha["matching_rounds"])
        bindings = [b["seq"] for b in ha.get("seq_bindings", [])]
        q1_owner = PICKUP
        q1_basis = [
            f"摘要 H={h[:16]}… 同时等于 {rounds} 对该旧端的确定字节（两轮字节完全相同）",
            "SHA-256 只绑定字节内容，不绑定发布轮次；H 相同则字节层认轮不可行",
            f"平台侧仍有带 seq 的领取/回执记录：{bindings}（同一 H 对应多个 seq，单凭 H 仍不能选）",
        ]
        q1_actions = [
            "向旧代理运维/代理本机取应用日志，找回这张回单对应的取件序号 seq",
            "用 seq 在 offers/receipts/events 中做绑定校验（本工具 `diagnose --recovered-seq <seq>` 可直接复算）",
            "核对回单导出链路，确认遗失的是 seq 字段而非整条回执",
        ]
        q1_needed = [
            "丢失的取件序号 seq（代理日志、原始回单、领取响应存档任一）",
            "或带 seq 的回执导出；平台 SQLite 中 offers/receipts/events 需保持一致",
        ]
    elif ha["verdict"] == "specific_content":
        r = ha["matching_rounds"][0]
        q1_owner = PICKUP
        q1_basis = [
            f"H 只命中 release #{r['release_id']}（rev#{r['revision_id']}）的字节，字节唯一性可作强佐证",
            "但严格认定仍需 seq 绑定，因为摘要本身不含轮次坐标",
        ]
        q1_actions = ["用回执 seq 做链上复核后闭环", "检查代理是否实际应用并回报该 seq"]
        q1_needed = ["回执 seq 或等价领取记录"]
    else:  # unmatched
        q1_owner = PICKUP
        q1_basis = ["H 无法由该线任何已发布封存版对该端复算得到",
                    "可能来自未封存草稿、其他实例/环境或摘要转录错误"]
        q1_actions = ["核查回单来源环境与导出转录", "比对代理实际拉取的状态库路径", "必要时按候选生成性结论分流改稿"]
        q1_needed = ["回单来源系统信息", "代理侧制品存档", "状态库一致性备份"]

    items.append({
        "question": f"包摘要 {h[:12]}… 对应的包到底是哪一轮发布？",
        "owner": q1_owner,
        "owner_label": "取件调查（代理拉取 / offers / receipts / 审计链）",
        "basis": q1_basis,
        "evidence_needed": q1_needed,
        "next_actions": q1_actions,
    })

    # 问题二：预览里的新值能否到旧端？
    if blocked and not blocked["target_evaluation"].get("generatable"):
        te = blocked["target_evaluation"]
        combo = blocked["exclusive_combo"]
        q2_owner = EDITOR
        q2_basis = [
            f"值班看到的新值对应候选《{blocked['title']}》：旧端合成有效值含 compression=gzip",
            f"该叠层组合的命中清单 {combo['matched_layers_on_target']} 在全样本仅命中 {combo['nodes_with_identical_combo']}（独占性已证明）",
            f"真实管线编码被拒：{te['error']} —— {te['message']}；代际 1 只能表达整数秒且 compression=off",
            f"封存预检失败并阻止封存（{blocked['seal_attempt']['error'] if blocked.get('seal_attempt') else 'compatibility_blocked'}），系统中不存在该候选的任何制品字节",
            "结论：只能证明该候选“不能生成/不能下发”，它不可能产出回单里的 H",
        ]
        q2_actions = [
            "改稿人修改叠层：为该旧端追加更高优先序的 compression=off（或 null 删除）回退层，或把压缩/毫秒值改成代际 1 可表达形式",
            "或为 old-relay-07 升级协议代际到 2 后再保留 gzip/毫秒字段（登记时协议固定，需走端身份变更流程）",
            "修改后用该端预览确认 compatible=true 再封存；可对照样本中的 candidate-repaired",
            "在值班记录上补注：预览同时给出 compatible=false 与错误码，“看到新值”不等于“可下发”",
        ]
        q2_needed = ["候选草稿代数与叠层 ID", "该端标签集与协议代际（登记起固定）", "改稿人确认期望的旧端取值"]
    elif blocked and blocked["target_evaluation"].get("generatable"):
        q2_owner = EDITOR
        q2_basis = ["候选在该端可以生成字节；若它尚未封存发布，需改稿人走完封存/试发流程",
                    "若候选字节恰为 H 但无发布记录，则转取件/运维排查绕过流程"]
        q2_actions = ["封存候选并按席位试发", "核对预览与封存摘要一致"]
        q2_needed = ["草稿代数", "封存与发布记录"]
    else:
        q2_owner = EDITOR
        q2_basis = ["未在取证包中找到值班记录所指的预览候选，需改稿人提供当时预览的草稿/叠层"]
        q2_actions = ["提供值班时刻的草稿代数或封存版本", "重放预览并导出命中清单与协议结果"]
        q2_needed = ["草稿 ID/代数", "预览选定的端与时间"]

    items.append({
        "question": "值班记录“预览里看到了新值”所指的候选，对该旧端能否生成并下发？",
        "owner": q2_owner,
        "owner_label": "改稿人（配置线草稿 / 标签叠层作者）",
        "basis": q2_basis,
        "evidence_needed": q2_needed,
        "next_actions": q2_actions,
    })

    # 总交接建议：两条线并行，但按当前证据状态给出“先交给谁”。
    if chain["verdict"] == "specific_round":
        primary = PICKUP
        summary = ("轮次已凭 seq 链认到具体一轮，取件线可闭环；"
                   "预览新值候选被证明对旧端不可生成，仍需改稿人修叠层（独立工作流）。")
    elif ha["verdict"] == "ambiguous_round":
        primary = PICKUP
        summary = ("当前证据只能证明 H 是两轮同字节的共享内容、轮次不可由摘要认定；"
                   "第一棒交给取件调查找回 seq 绑定。与此同时，预览新值候选已被证明"
                   "在独占叠层下无法对该旧端生成，第二棒交给改稿人修稿——两条线互不阻塞。")
    elif ha["verdict"] == "unmatched" and blocked and not blocked["target_evaluation"].get("generatable"):
        primary = EDITOR
        summary = ("H 不在任何已发布轮次中，而预览候选已被证明不能生成："
                   "“新值”线明确归改稿人；H 的来源另由取件/运维核查环境与导出。")
    else:
        primary = PICKUP
        summary = "先由取件调查补齐 seq/链路证据，再按候选生成性结论决定是否转改稿人。"

    return {"primary_owner": primary, "summary": summary, "handoffs": items}


def analyze(brief: dict, bundle: dict, recovered_seq: int | None = None) -> dict:
    """对一份简讯执行一轮完整诊断。``recovered_seq`` 为找回的领取序号（可空）。"""
    node = brief["node"]
    h = brief["receipt_summary"]["sha256"]
    catalog = round_catalog(bundle, node)

    matching = []
    seq_bindings = []
    for entry in catalog:
        synth_sha = entry["synthesis"].get("sha256")
        if synth_sha == h:
            matching.append({
                "release_id": entry["release_id"],
                "revision_id": entry["revision_id"],
                "revision_title": entry["revision_title"],
                "release_stage": entry["release_stage"],
                "sha256": synth_sha,
            })
        for offer in entry["offers"]:
            if offer["sha256"] == h and offer["receipt"] is not None:
                seq_bindings.append({
                    "seq": offer["seq"],
                    "release_id": entry["release_id"],
                    "revision_id": entry["revision_id"],
                    "result": offer["receipt"]["result"],
                    "received_ms": offer["receipt"]["received_ms"],
                    "digest_cross_checked": offer["payload_matches_recompute"]
                    and offer["receipt"]["digest_matches_offer"],
                })

    if len(matching) >= 2:
        attr_verdict = "ambiguous_round"
        statement = (
            f"摘要 H 同时等于 {len(matching)} 轮发布对 {node} 的合成字节"
            f"（release {[m['release_id'] for m in matching]}）；"
            "两轮内容字节完全相同，包摘要本身无法把包认到具体一轮。"
        )
    elif len(matching) == 1:
        attr_verdict = "specific_content"
        statement = f"H 只与 release #{matching[0]['release_id']}（revision #{matching[0]['revision_id']}）的字节一致。"
    else:
        attr_verdict = "unmatched"
        statement = "H 与该线任何已发布轮次对该端的确定字节都不一致。"

    chain = _verify_chain(bundle, brief, recovered_seq) if recovered_seq is not None else {
        "verdict": "not_provided", "seq": None, "checks": [], "attribution": None,
        "note": "简讯中没有 seq；未提供找回的领取序号，本轮只做摘要层与候选层诊断。",
    }

    candidates = _candidate_analysis(bundle, node)
    report = {
        "schema": "mantlecut-forensics-report/1",
        "case_id": brief.get("case_id"),
        "brief": brief,
        "target_node": node,
        "digest": h,
        "round_catalog": catalog,
        "hash_attribution": {
            "verdict": attr_verdict,
            "statement": statement,
            "matching_rounds": matching,
            "byte_collision": len(matching) >= 2,
            "seq_bindings": seq_bindings,
        },
        "chain": chain,
        "candidates": candidates,
    }
    report["routing"] = _routing(brief, report)
    return report


def diagnose_levels(brief: dict, bundle: dict) -> dict:
    """用同一份简讯跑三个证据层级：降级摘要 / 找回 seq=各绑定 / 汇总。"""
    degraded = analyze(brief, bundle)
    demonstrations = []
    for binding in degraded["hash_attribution"]["seq_bindings"]:
        demonstrations.append({
            "recovered_seq": binding["seq"],
            "report": analyze(brief, bundle, recovered_seq=binding["seq"]),
        })
    return {"degraded": degraded, "chain_demonstrations": demonstrations}


def self_checks(bundle: dict, brief: dict) -> list[dict]:
    """样本必须自证的八个事实点；``cli run`` 用它做回归门禁。"""
    levels = diagnose_levels(brief, bundle)
    degraded = levels["degraded"]
    checks: list[dict] = []

    def check(cid: str, ok: bool, detail: str):
        checks.append({"id": cid, "ok": bool(ok), "detail": detail})

    catalog = degraded["round_catalog"]
    by_release = {c["release_id"]: c for c in catalog}
    r1, r2 = by_release.get(1), by_release.get(2)
    h = brief["receipt_summary"]["sha256"]

    check("A1-two-rounds-same-bytes",
          r1 is not None and r2 is not None
          and r1["synthesis"].get("sha256") == h == r2["synthesis"].get("sha256")
          and r1["synthesis"].get("payload_text") == r2["synthesis"].get("payload_text"),
          f"R1/R2 对 {brief['node']} 的字节同为 {h[:20]}… 且逐字节相等")

    seqs1 = [o["seq"] for o in r1["offers"] if o["sha256"] == h] if r1 else []
    seqs2 = [o["seq"] for o in r2["offers"] if o["sha256"] == h] if r2 else []
    check("A2-rounds-are-distinct",
          r1 and r2 and r1["revision_id"] != r2["revision_id"]
          and r1["release_id"] != r2["release_id"] and bool(set(seqs1) & set(seqs2)) is False
          and seqs1 and seqs2,
          f"两轮 release/revision 不同；目标端同摘要领取 seq 分别为 {seqs1} 与 {seqs2}")

    blocked = next((c for c in degraded["candidates"] if c["key"] == "candidate-blocked"), None)
    te = blocked["target_evaluation"] if blocked else {}
    check("B1-blocked-candidate-un-generatable",
          bool(blocked) and te.get("generatable") is False and te.get("error") == "legacy_compression",
          f"独占叠层候选在 {brief['node']} 编码被拒：{te.get('error')} {te.get('message')}")

    combo = blocked["exclusive_combo"] if blocked else {}
    check("B2-combo-hits-only-target",
          combo.get("unique_to_target") is True
          and combo.get("nodes_with_identical_combo") == [brief["node"]],
          f"叠层组合 {combo.get('matched_layers_on_target')} 命中端 = {combo.get('nodes_with_identical_combo')}")

    seal = blocked.get("seal_attempt") if blocked else None
    check("B3-seal-gate-blocks-candidate",
          bool(seal) and seal.get("ok") is False and seal.get("error") == "compatibility_blocked",
          f"封存被真实门禁拒绝：{seal.get('error') if seal else None}")

    repaired = next((c for c in degraded["candidates"] if c["key"] == "candidate-repaired"), None)
    rt = repaired["target_evaluation"] if repaired else {}
    check("B4-repaired-candidate-generatable",
          bool(repaired) and rt.get("generatable") is True
          and (repaired.get("seal_result") or {}).get("ok") is True,
          f"修复候选在旧端可编码 sha={rt.get('sha256')} 且封存成功")

    # 阳性对照：候选在旧端合成出的规范有效值（含 compression=gzip）本身合法，
    # 换代际 2 编码即可成功 —— 失败原因是旧端协议代际，而不是配置形状非法。
    peer_ok = False
    peer_detail = "候选目标有效值缺失"
    if blocked and te.get("effective"):
        try:
            modern_payload = wire.encode(dict(te["effective"]), 2)
            peer_ok = b"gzip" in modern_payload
            peer_detail = (
                f"同一规范值按代际 2 编码成功：{modern_payload.decode('utf-8')[:110]}…"
            )
        except Rejected as exc:
            peer_detail = f"代际 2 编码也被拒：{exc.code} {exc}"
    check("B5-value-expressible-on-protocol2",
          peer_ok,
          peer_detail + "；证明不可下发源于 old-relay-07 的代际 1 表达边界")

    check("D1-degraded-verdict-ambiguous",
          degraded["hash_attribution"]["verdict"] == "ambiguous_round",
          f"仅摘要层判定：{degraded['hash_attribution']['verdict']}")

    demos = {d["recovered_seq"]: d["report"]["chain"] for d in levels["chain_demonstrations"]}
    seq_r2 = seqs2[-1] if seqs2 else None
    seq_r1 = seqs1[-1] if seqs1 else None
    ok_r2 = demos.get(seq_r2, {}).get("verdict") == "specific_round" and \
        demos[seq_r2]["attribution"]["release_id"] == 2
    ok_r1 = demos.get(seq_r1, {}).get("verdict") == "specific_round" and \
        demos[seq_r1]["attribution"]["release_id"] == 1
    check("D2-recovered-seq-attributes-round",
          bool(ok_r1 and ok_r2),
          f"找回 seq={seq_r1} → R1；seq={seq_r2} → R2；seq 是同字节下的唯一轮次判别键")

    owners = {item["owner"] for item in degraded["routing"]["handoffs"]}
    check("R1-routing-covers-both-owners",
          {PICKUP, EDITOR} <= owners,
          f"交接路由包含 {sorted(owners)}：取件线与改稿线各有明确去向")

    return checks
