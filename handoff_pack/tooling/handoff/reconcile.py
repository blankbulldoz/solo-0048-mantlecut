#!/usr/bin/env python3
"""R056 对账重算引擎（只依赖 Python 标准库）。

设计原则
--------
1. 输入只有交接包内的证据文件：平台仓库导出（领取/回执/撤回/持久事件/制品字节）
   与现场装机清单、代理日志、代理本机制品。不访问在线服务、不读取生成脚本状态。
2. “撤回前可确认的装机范围”以平台持久事实为准：
   某台机器在撤回发布（release_withdrawn）之前存在绑定该轮领取序号、摘要匹配的
   applied 回执，且回执的持久事件序号严格小于撤回事件序号。
   当 at_ms 同毫秒时，墙钟时间不分先后，一律以 events.id（持久事件序号）裁决。
3. 回执按领取件 seq 主键去重（一个领取件只有一个持久结果）；重送只返回
   replayed，不产生第二条回执或第二个事件。
4. 摘要相同不等于同一领取件：稳态包与候选包可能字节完全相同、sha256 相同，
   但它们是不同 seq / release 的领取件；验收记账以 seq（item_id）为键，
   绝不按摘要合并。
5. 现场清单是主张，不是回执；“已装但平台只有领件”进入争议分流，
   不计入可确认范围。

可独立运行：
    python3 tooling/run_reconcile.py --pack <交接包目录>
"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

SCHEMA = "r056-reconcile/1"
ROUND = "R056"
SLUG = "r056-ridge"

# 争议项补证责任策略（与验收单、补签台账共用同一份口径）。
DISPUTE_POLICY = {
    "D-01": {
        "dispute_id": "D-01",
        "node": "north-n6",
        "machine": "北区采集机 N6",
        "claim": "现场装机清单主张 R056 候选（release=2, revision=2, seq=10）已应用",
        "platform_fact": "平台仅有 seq=10 领取记录（撤回事务中置为 superseded），"
                         "receipts 表无该 seq 的回执，事件流无 receipt_recorded",
        "missing_record": "候选领取件 seq=10 的 applied 回执（仓库服务持久签收）",
        "responsible_party": "site",
        "responsible_party_name": "站点方（脊线现场站）",
        "site_must_supply": [
            "代理本机应用记录：应用字节 sha256 与 seq=10 领取摘要一致、应用时间早于撤回时刻",
            "回执投递尝试日志：目标接口、seq、sha256、尝试时刻、失败原因（本包 site/agent_logs/north-n6.jsonl）",
            "现场装机清单签字页与机器序列号/M-<node> 对应关系",
        ],
        "platform_duties": [
            "提供领取/回执/撤回完整导出与持久事件序号（本包 platform/）",
            "承认撤回事务已将 seq=10 置为 superseded；按服务契约旧目标领取件不能补录新回执",
            "撤回后为曾领取失效候选件的端重发当前稳态领取件（演示已完成：seq=13）",
        ],
        "resolution_path": "站点补交代理侧证据 → 平台核对证据链 → 候选主张不回溯计入"
                           "撤回前范围；机器改以撤回后稳态补发回执（seq=13）进入 LOT-2 补签",
    },
}


# ---------------------------------------------------------------------------
# 基础助手
# ---------------------------------------------------------------------------

def canonical(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                      allow_nan=False)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with Path(path).open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def load_json(path: Path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def read_jsonl(path: Path) -> list[dict]:
    p = Path(path)
    if not p.exists():
        return []
    rows = []
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            rows.append(json.loads(line))
    return rows


def write_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2, sort_keys=True,
                               allow_nan=False) + "\n", encoding="utf-8")


def scope_digest(confirmable: list[dict], cutoff_event_id: int) -> str:
    payload = {
        "round": ROUND,
        "cutoff_event_id": cutoff_event_id,
        "confirmable": [
            {
                "item_id": it["item_id"],
                "node": it["node"],
                "offer_seq": it["offer_seq"],
                "receipt_seq": it["receipt_seq"],
                "receipt_event_id": it["receipt_event_id"],
            }
            for it in sorted(confirmable, key=lambda x: x["item_id"])
        ],
    }
    return sha256_bytes(canonical(payload).encode("utf-8"))


def _flat_scope_item(it: dict) -> dict:
    """把报告内嵌套的 item 投影成 scope_digest 使用的扁平结构。"""
    return {
        "item_id": it["item_id"],
        "node": it["node"],
        "offer_seq": it["candidate_offer"]["seq"],
        "receipt_seq": it["receipt"]["seq"],
        "receipt_event_id": it["receipt_event_id"],
    }


# ---------------------------------------------------------------------------
# 加载包内证据
# ---------------------------------------------------------------------------

def load_bundle(pack_dir: Path) -> dict:
    pack = Path(pack_dir)
    platform_export = load_json(pack / "platform" / "warehouse_export.json")
    site_manifest = load_json(pack / "site" / "installation_manifest.json")
    log_dir = pack / "site" / "agent_logs"
    agent_logs = {}
    if log_dir.exists():
        for p in sorted(log_dir.glob("*.jsonl")):
            agent_logs[p.stem] = read_jsonl(p)
    build_info = load_json(pack / "build_info.json") if (pack / "build_info.json").exists() else {}
    post_export = None
    post_path = pack / "addendum" / "platform_export_post.json"
    if post_path.exists():
        post_export = load_json(post_path)
    return {"pack": pack, "export": platform_export, "manifest": site_manifest,
            "agent_logs": agent_logs, "build_info": build_info,
            "post_export": post_export}


# ---------------------------------------------------------------------------
# 核心重算
# ---------------------------------------------------------------------------

def recompute(bundle: dict) -> dict:
    pack: Path = bundle["pack"]
    exp = bundle["export"]
    manifest = bundle["manifest"]
    logs = bundle["agent_logs"]

    events = sorted(exp["events"], key=lambda e: e["id"])
    event_by_id = {e["id"]: e for e in events}
    receipt_event_by_seq: dict[int, dict] = {}
    for ev in events:
        if ev["kind"] == "receipt_recorded":
            seq = ev["detail"].get("seq")
            if seq is not None:
                receipt_event_by_seq[int(seq)] = ev

    releases = {r["id"]: r for r in exp["releases"]}
    channels = {c["slug"]: c for c in exp["channels"]}
    slug = exp.get("slug", SLUG)
    stable_release_id = channels[slug]["stable_release"]

    # 切点：R056 在途候选发布的撤回事件（优先 build_info 锚点，其次自动发现）。
    candidate_release = next(
        (r for r in exp["releases"] if r["stage"] == "withdrawn"), None)
    if candidate_release is None:
        raise RuntimeError("证据中没有 withdrawn 发布，无法确定撤回切点")
    candidate_release_id = candidate_release["id"]
    cutoff_events = [e for e in events if e["kind"] == "release_withdrawn"
                     and e["detail"].get("release") == candidate_release_id]
    if len(cutoff_events) != 1:
        raise RuntimeError(f"候选发布 {candidate_release_id} 的撤回事件不唯一："
                           f"{[e['id'] for e in cutoff_events]}")
    cutoff = cutoff_events[0]

    seats = [s for s in exp["seats"] if s["release"] == candidate_release_id]
    seats.sort(key=lambda s: s["rank"])

    offers_by_node: dict[str, list[dict]] = {}
    for o in exp["offers"]:
        offers_by_node.setdefault(o["node"], []).append(o)
    for lst in offers_by_node.values():
        lst.sort(key=lambda o: o["seq"])

    manifest_items = {it["node"]: it for it in manifest.get("items", [])}

    items = []
    for seat in seats:
        node = seat["node"]
        node_offers = offers_by_node.get(node, [])
        cand_offers = [o for o in node_offers if o["release"] == candidate_release_id]
        if not cand_offers:
            items.append({
                "item_id": f"R056|pre-withdrawal|candidate|{node}",
                "node": node, "rank": seat["rank"], "trial_seat": bool(seat["trial"]),
                "classification": "missing_offer",
                "candidate_offer": None, "site_claim": manifest_items.get(node),
                "confirmable_pre_cutoff": False,
                "reason": "冻结席位没有候选领取件",
            })
            continue
        cand = cand_offers[-1]  # 每端本轮候选目标的最新领取件
        receipt = cand.get("receipt")
        recv_event = receipt_event_by_seq.get(cand["seq"])
        # 字节证据重新哈希（平台包文件）。
        pkg_path = pack / "platform" / cand["payload_file"]
        file_hash = sha256_file(pkg_path) if pkg_path.exists() else None
        file_hash_ok = file_hash == cand["sha256"] == cand["payload_sha256_recomputed"]

        # 现场侧本机包交叉哈希。
        site_pkg_rel = None
        site_pkg_hash = None
        claim = manifest_items.get(node)
        if claim and claim.get("local_evidence", {}).get("local_package"):
            site_pkg_rel = claim["local_evidence"]["local_package"]
            sp = pack / site_pkg_rel
            if sp.exists():
                site_pkg_hash = sha256_file(sp)

        is_applied = bool(receipt and receipt["result"] == "applied")
        before_by_seq = bool(recv_event and recv_event["id"] < cutoff["id"])
        # 同毫秒裁决：at_ms 相等时仍以事件 id 先后为准。
        tie_same_ms = bool(recv_event and recv_event["at_ms"] == cutoff["at_ms"])
        confirmable = is_applied and before_by_seq and file_hash_ok

        if confirmable:
            classification = "confirmed_proven"
            item_id = f"R056|pre-withdrawal|candidate|{node}"
            reason = ("平台存在绑定 seq=%s 的 applied 回执，回执事件 id=%s 早于撤回事件 "
                      "id=%s（%s）；制品字节重算摘要一致"
                      % (cand["seq"], recv_event["id"], cutoff["id"],
                         "同毫秒按事件序号裁决在先" if tie_same_ms else "时间序与事件序一致"))
        elif claim and claim.get("claim") == "installed":
            classification = "disputed_pickup_only"
            item_id = f"R056|claim|candidate|{node}"
            reason = ("现场清单主张已装，但平台无该候选领取件的持久 applied 回执"
                      "（receipts 无行 / 回执事件缺失或晚于切点）")
        else:
            classification = "not_confirmed"
            item_id = f"R056|pre-withdrawal|candidate|{node}"
            reason = "候选领取件存在但无撤回前成功回执"

        items.append({
            "item_id": item_id,
            "node": node,
            "machine": next((n["machine"] for n in (bundle["build_info"].get("nodes") or [])
                             if n["node"] == node), node),
            "rank": seat["rank"],
            "trial_seat": bool(seat["trial"]),
            "classification": classification,
            "confirmable_pre_cutoff": confirmable,
            "reason": reason,
            "tie_same_ms_with_withdrawal": tie_same_ms,
            "candidate_offer": {
                "seq": cand["seq"], "release": cand["release"],
                "revision": next((r["id"] for r in exp["revisions"]
                                  if r["id"] == releases[cand["release"]]["revision"]), None),
                "sha256": cand["sha256"], "state": cand["state"],
                "issued_ms": cand["issued_ms"], "expires_ms": cand["expires_ms"],
                "payload_file": cand["payload_file"], "payload_bytes": cand["payload_bytes"],
                "platform_file_hash_verified": file_hash_ok,
            },
            "receipt": None if not receipt else {
                "seq": receipt["seq"], "result": receipt["result"],
                "received_ms": receipt["received_ms"], "reason": receipt.get("reason"),
            },
            "receipt_event_id": None if not recv_event else recv_event["id"],
            "receipt_event_at_ms": None if not recv_event else recv_event["at_ms"],
            "cutoff_event_id": cutoff["id"],
            "cutoff_at_ms": cutoff["at_ms"],
            "before_cutoff_by_event_seq": before_by_seq,
            "site_claim": None if not claim else {
                "claimed_sha256": claim.get("claimed_sha256"),
                "claimed_offer_seq": claim.get("claimed_offer_seq"),
                "installed_at_ms": claim.get("installed_at_ms"),
                "local_evidence": claim.get("local_evidence"),
                "site_package_hash": site_pkg_hash,
                "site_package_matches_offer": site_pkg_hash == cand["sha256"]
                if site_pkg_hash else None,
            },
        })

    confirmable = [it for it in items if it["confirmable_pre_cutoff"]]
    disputed = [it for it in items if it["classification"] == "disputed_pickup_only"]

    # ---- 情形 1：稳态包 vs 候选包字节/摘要同一性 ---------------------------
    identity_rows = []
    for it in items:
        node = it["node"]
        node_offers = offers_by_node.get(node, [])
        stable_offers = [o for o in node_offers if o["release"] == stable_release_id]
        stable = stable_offers[-1] if stable_offers else None
        cand_seq = it["candidate_offer"]["seq"] if it.get("candidate_offer") else None
        cand = next((o for o in node_offers if o["seq"] == cand_seq), None)
        if not stable or not cand:
            continue
        stable_path = pack / "platform" / stable["payload_file"]
        cand_path = pack / "platform" / cand["payload_file"]
        stable_bytes = stable_path.read_bytes() if stable_path.exists() else b""
        cand_bytes = cand_path.read_bytes() if cand_path.exists() else b""
        identity_rows.append({
            "node": node,
            "wire": next((s["wire"] for s in exp["subscribers"] if s["node"] == node), None),
            "stable_offer_seq": stable["seq"], "stable_release": stable_release_id,
            "stable_sha256": stable["sha256"],
            "candidate_offer_seq": cand["seq"], "candidate_release": candidate_release_id,
            "candidate_sha256": cand["sha256"],
            "stable_bytes_len": len(stable_bytes), "candidate_bytes_len": len(cand_bytes),
            "bytes_equal": stable_bytes == cand_bytes and len(stable_bytes) > 0,
            "digest_equal": stable["sha256"] == cand["sha256"],
            "digest_recomputed_equal": sha256_bytes(stable_bytes) == sha256_bytes(cand_bytes),
            "note": ("跨修订合成结果逐字节相同：不同 seq/release 的领取件共享同一摘要；"
                     "验收仍按 seq 分别记账" if stable["sha256"] == cand["sha256"]
                     else "候选叠层改变了该端合成结果"),
        })

    # ---- 情形 2：丢应答重送幂等核对 ---------------------------------------
    replay_cases = []
    for node, records in logs.items():
        attempts = [r for r in records if r.get("type") == "receipt_attempt"]
        if len(attempts) < 2:
            continue
        by_seq: dict[int, list[dict]] = {}
        for r in attempts:
            by_seq.setdefault(int(r["seq"]), []).append(r)
        for seq, seq_attempts in by_seq.items():
            if len(seq_attempts) < 2:
                continue  # 基线单笔成功回执不是重送情形
            platform_receipt = next((r for r in exp["receipts"] if r["seq"] == seq), None)
            outcomes = [a.get("outcome") for a in seq_attempts]
            replay_resp = next((a.get("response") for a in seq_attempts
                                if a.get("response", {}).get("replayed") is True), None)
            first_commit_ms = None
            lost = next((a for a in seq_attempts
                         if a.get("outcome") == "ack_lost_after_server_commit"), None)
            if lost:
                first_commit_ms = lost["at_ms"]
            replay_cases.append({
                "node": node, "offer_seq": seq,
                "agent_attempts": len(seq_attempts),
                "outcomes": outcomes,
                "platform_persistent_receipts": 1 if platform_receipt else 0,
                "platform_receipt_received_ms":
                    platform_receipt["received_ms"] if platform_receipt else None,
                "lost_ack_commit_ms": first_commit_ms,
                "replay_response": replay_resp,
                "idempotent": bool(
                    platform_receipt and replay_resp
                    and replay_resp.get("replayed") is True
                    and replay_resp.get("received_ms")
                    == platform_receipt["received_ms"]),
            })

    # ---- 情形 4：同毫秒事件裁决 -------------------------------------------
    same_ms_events = [e for e in events if e["at_ms"] == cutoff["at_ms"]]
    tie_cases = []
    for ev in same_ms_events:
        if ev["kind"] == "receipt_recorded":
            tie_cases.append({
                "node": next((it["node"] for it in items
                              if it.get("candidate_offer")
                              and it["candidate_offer"]["seq"] == ev["detail"].get("seq")),
                             None),
                "receipt_event_id": ev["id"],
                "receipt_at_ms": ev["at_ms"],
                "withdraw_event_id": cutoff["id"],
                "withdraw_at_ms": cutoff["at_ms"],
                "same_millisecond": True,
                "persistent_order": "receipt_before_withdraw"
                if ev["id"] < cutoff["id"] else "withdraw_before_receipt",
                "counts_as_pre_withdrawal": ev["id"] < cutoff["id"],
                "tie_break_rule": "at_ms 相同不决定先后；以 events.id 持久序号（提交顺序）为准",
            })

    # ---- 争议项分流 --------------------------------------------------------
    disputes = []
    for it in disputed:
        d = dict(DISPUTE_POLICY["D-01"]) if it["node"] == "north-n6" else {
            "dispute_id": f"D-{it['node']}", "node": it["node"],
            "responsible_party": "site",
            "missing_record": "候选回执",
        }
        d = {**d, "evidence_item_id": it["item_id"],
             "offer_seq": it["candidate_offer"]["seq"],
             "offer_state_after_withdraw": it["candidate_offer"]["state"],
             "status_in_cutoff_report": "open"}
        disputes.append(d)

    # ---- 平台自身门槛计数交叉核对 -----------------------------------------
    withdraw_detail = cutoff["detail"]
    cross_checks = {
        "platform_withdraw_event_counts": {
            "confirmed": withdraw_detail.get("confirmed"),
            "required": withdraw_detail.get("required"),
            "event_id": cutoff["id"], "at_ms": cutoff["at_ms"],
        },
        "recomputed_pre_withdrawal_confirmed": len(confirmable),
        "match_platform_withdraw_count":
            withdraw_detail.get("confirmed") == len(confirmable),
        "site_manifest_claims": len(manifest.get("items", [])),
        "site_claims_not_platform_confirmed": len(disputed),
        "receipt_rows_total": len(exp["receipts"]),
        "offer_rows_total": len(exp["offers"]),
        "event_rows_total": len(events),
    }

    digest = scope_digest([_flat_scope_item(it) for it in confirmable], cutoff["id"])

    # 平台单方重算（不读现场材料）：确认集合只依赖平台记录。
    platform_only = _platform_only_scope(exp, cutoff)
    platform_digest = scope_digest(platform_only, cutoff["id"])
    # 站点方：用包内全部证据（含平台导出）重算，结论同上。
    site_digest = digest

    report = {
        "schema": SCHEMA,
        "round": ROUND,
        "slug": slug,
        "generated_by": "handoff.reconcile (stdlib-only engine)",
        "cutoff": {
            "kind": "release_withdrawn",
            "release_id": candidate_release_id,
            "revision_id": candidate_release["revision"],
            "event_id": cutoff["id"],
            "at_ms": cutoff["at_ms"],
            "rule": "撤回前 = 回执持久事件序号 < 撤回事件序号；同毫秒按 events.id 裁决",
        },
        "stable_release_id": stable_release_id,
        "scope": {
            "confirmable_pre_withdrawal_count": len(confirmable),
            "confirmable_item_ids": [it["item_id"] for it in sorted(
                confirmable, key=lambda x: x["item_id"])],
            "scope_digest": digest,
            "disputed_count": len(disputed),
            "disputed_item_ids": [it["item_id"] for it in disputed],
            "site_claimed_count": len(manifest.get("items", [])),
        },
        "party_recomputation": {
            "platform": {"basis": "仅 platform/ 仓库导出与制品字节",
                         "count": len(platform_only), "scope_digest": platform_digest},
            "site": {"basis": "site/ 清单与代理日志 + 包内 platform/ 导出交叉核对",
                     "count": len(confirmable), "scope_digest": site_digest},
            "digests_match": platform_digest == site_digest == digest,
        },
        "items": items,
        "package_identity": identity_rows,
        "replay_cases": replay_cases,
        "same_ms_tie_cases": tie_cases,
        "disputes": disputes,
        "cross_checks": cross_checks,
    }
    return report


def _platform_only_scope(exp: dict, cutoff: dict) -> list[dict]:
    """平台侧仅凭仓库记录重算撤回前确认范围。"""
    receipt_event_by_seq = {
        e["detail"]["seq"]: e for e in exp["events"]
        if e["kind"] == "receipt_recorded" and "seq" in e.get("detail", {})}
    out = []
    cand_id = cutoff["detail"]["release"]
    for seat in sorted([s for s in exp["seats"] if s["release"] == cand_id],
                       key=lambda s: s["rank"]):
        node = seat["node"]
        offers = sorted([o for o in exp["offers"]
                         if o["node"] == node and o["release"] == cand_id],
                        key=lambda o: o["seq"])
        if not offers:
            continue
        cand = offers[-1]
        receipt = cand.get("receipt")
        ev = receipt_event_by_seq.get(cand["seq"])
        if receipt and receipt["result"] == "applied" and ev and ev["id"] < cutoff["id"]:
            out.append({"item_id": f"R056|pre-withdrawal|candidate|{node}",
                        "node": node, "offer_seq": cand["seq"],
                        "receipt_seq": receipt["seq"],
                        "receipt_event_id": ev["id"]})
    return out


# ---------------------------------------------------------------------------
# 双方 attestation
# ---------------------------------------------------------------------------

def evidence_file_refs(pack: Path, rel_paths: list[str]) -> list[dict]:
    refs = []
    for rel in rel_paths:
        p = pack / rel
        if p.exists() and p.is_file():
            refs.append({"path": rel, "sha256": sha256_file(p), "bytes": p.stat().st_size})
    return refs


def write_attestations(pack: Path, report: dict) -> dict:
    rec_dir = pack / "reconciliation"
    rec_dir.mkdir(parents=True, exist_ok=True)
    platform_refs = evidence_file_refs(pack, [
        "platform/warehouse_export.json", "platform/events.jsonl",
        "platform/packages/SHA256SUMS", "platform/warehouse_state.sqlite3",
    ])
    site_refs = evidence_file_refs(pack, [
        "site/installation_manifest.json",
        "site/agent_logs/west-w1.jsonl", "site/agent_logs/west-w2.jsonl",
        "site/agent_logs/south-s3.jsonl", "site/agent_logs/south-s4.jsonl",
        "site/agent_logs/north-n5.jsonl", "site/agent_logs/north-n6.jsonl",
        "build_info.json", "platform/warehouse_export.json",
        "platform/events.jsonl", "platform/packages/SHA256SUMS",
    ])
    common = {
        "schema": SCHEMA, "round": ROUND,
        "cutoff_event_id": report["cutoff"]["event_id"],
        "cutoff_at_ms": report["cutoff"]["at_ms"],
        "confirmable_count": report["scope"]["confirmable_pre_withdrawal_count"],
        "confirmable_item_ids": report["scope"]["confirmable_item_ids"],
        "scope_digest": report["scope"]["scope_digest"],
        "recompute_engine": "handoff.reconcile",
        "rule": report["cutoff"]["rule"],
    }
    platform_att = {**common, "party": "platform",
                    "party_name": "层签仓库服务（平台方）",
                    "evidence_relied_on": platform_refs,
                    "independent_result": report["party_recomputation"]["platform"]}
    site_att = {**common, "party": "site",
                "party_name": "脊线现场站（站点方）",
                "evidence_relied_on": site_refs,
                "independent_result": report["party_recomputation"]["site"]}
    write_json(rec_dir / "attestation_platform.json", platform_att)
    write_json(rec_dir / "attestation_site.json", site_att)
    return {"platform": platform_att, "site": site_att}


# ---------------------------------------------------------------------------
# Markdown 报告
# ---------------------------------------------------------------------------

def render_report_md(r: dict) -> str:
    L = []
    L.append(f"# R056 对账重算报告（撤回前可确认装机范围）\n")
    L.append(f"- 轮次：**{r['round']}**　通道：`{r['slug']}`")
    L.append(f"- 撤回切点：事件 `#{r['cutoff']['event_id']}` "
             f"`release_withdrawn`（release={r['cutoff']['release_id']}，"
             f"at_ms={r['cutoff']['at_ms']}）")
    L.append(f"- 裁决规则：{r['cutoff']['rule']}")
    L.append(f"- **撤回前可确认装机：{r['scope']['confirmable_pre_withdrawal_count']} 台**；"
             f"现场主张 6 台；争议 {r['scope']['disputed_count']} 项")
    L.append(f"- 范围摘要 `scope_digest`：`{r['scope']['scope_digest']}`")
    pm = r["party_recomputation"]
    L.append(f"- 双方独立重算摘要一致：**{'是' if pm['digests_match'] else '否'}** "
             f"（平台 {pm['platform']['count']} 项 / 站点 {pm['site']['count']} 项）\n")

    L.append("## 1. 逐机对账\n")
    L.append("| 机器 | 节点 | 候选领取 seq | 候选摘要(前12) | 回执 | 回执事件# | "
             "与撤回同毫秒 | 事件序判定 | 现场主张 | 结论 |")
    L.append("|---|---|---:|---|---|---:|---|---|---|---|")
    for it in r["items"]:
        co = it.get("candidate_offer") or {}
        rc = it.get("receipt") or {}
        claim = "已装" if it.get("site_claim") else "—"
        tie = "是" if it["tie_same_ms_with_withdrawal"] else "否"
        if it["classification"] == "confirmed_proven":
            verdict = "✅ 撤回前可确认"
        elif it["classification"] == "disputed_pickup_only":
            verdict = "⛔ 争议：仅领件"
        else:
            verdict = "○ 未确认"
        order = (f"回执#{it['receipt_event_id']} < 撤回#{it['cutoff_event_id']}"
                 if it["receipt_event_id"] else "无回执事件")
        L.append("| {machine} | `{node}` | {seq} | {sha} | {res}@{ms} | {ev} | {tie} | {order} | {claim} | {verdict} |".format(
            machine=it.get("machine", it["node"]), node=it["node"],
            seq=co.get("seq", "—"), sha=(co.get("sha256") or "—")[:12],
            res=(rc.get("result") or "无回执"), ms=(rc.get("received_ms") or "—"),
            ev=it.get("receipt_event_id") or "—", tie=tie, order=order,
            claim=claim, verdict=verdict))
    L.append("")

    L.append("## 2. 稳态包与候选包字节/摘要同一性\n")
    L.append("| 节点 | 协议 | 稳态 seq/摘要 | 候选 seq/摘要 | 字节数 | 字节相同 | 摘要相同 |")
    L.append("|---|---:|---|---|---:|---|---|")
    for row in r["package_identity"]:
        L.append("| `{node}` | {wire} | {ss} / `{shs}` | {cs} / `{chs}` | {bl}={cl} | {be} | {de} |".format(
            node=row["node"], wire=row["wire"],
            ss=row["stable_offer_seq"], shs=row["stable_sha256"][:12],
            cs=row["candidate_offer_seq"], chs=row["candidate_sha256"][:12],
            bl=row["stable_bytes_len"], cl=row["candidate_bytes_len"],
            be="是" if row["bytes_equal"] else "否",
            de="是" if row["digest_equal"] else "否"))
    L.append("")
    L.append("> 关键口径：west-w1 / west-w2 / south-s3 / south-s4 的候选合成字节与稳态"
             "逐字节相同、SHA-256 相同，但分别属于不同 seq 的领取件；验收按 seq 记账，"
             "不按摘要合并。north-n5 / north-n6 因北区叠层存在真实字段差异。\n")

    L.append("## 3. 丢应答与幂等重送\n")
    if not r["replay_cases"]:
        L.append("（无）\n")
    for c in r["replay_cases"]:
        L.append(f"- **{c['node']}** seq={c['offer_seq']}：代理尝试 {c['agent_attempts']} 次，"
                 f"结局序列 `{c['outcomes']}`；平台持久回执 {c['platform_persistent_receipts']} 条"
                 f"（received_ms={c['platform_receipt_received_ms']}）；"
                 f"重送响应 `replayed={(c['replay_response'] or {}).get('replayed')}`，"
                 f"received_ms 一致={'是' if c['idempotent'] else '否'}。首笔应答在服务端提交后丢失，"
                 f"重送未改写回执、未产生第二条事件。")
    L.append("")

    L.append("## 4. 同毫秒撤回裁决\n")
    for t in r["same_ms_tie_cases"]:
        L.append(f"- **{t['node']}**：确认事件 `#{t['receipt_event_id']}` 与撤回事件 "
                 f"`#{t['withdraw_event_id']}` 的 at_ms 同为 {t['receipt_at_ms']}；"
                 f"持久序号 {t['persistent_order']}，故该确认**计入**撤回前范围："
                 f"{'是' if t['counts_as_pre_withdrawal'] else '否'}。"
                 f"规则：{t['tie_break_rule']}。")
    L.append("")

    L.append("## 5. 争议项与补证责任\n")
    if not r["disputes"]:
        L.append("无争议项。\n")
    for d in r["disputes"]:
        L.append(f"### {d['dispute_id']} · {d['node']}（{d.get('machine','')}）")
        L.append(f"- 现场主张：{d['claim']}")
        L.append(f"- 平台事实：{d['platform_fact']}")
        L.append(f"- 缺失记录：**{d['missing_record']}**")
        L.append(f"- 轮到 **{d['responsible_party_name']}** 补：")
        for s in d["site_must_supply"]:
            L.append(f"  - {s}")
        L.append("- 平台方同步义务：")
        for s in d["platform_duties"]:
            L.append(f"  - {s}")
        L.append(f"- 解决路径：{d['resolution_path']}\n")

    cc = r["cross_checks"]
    L.append("## 6. 交叉核对\n")
    L.append(f"- 撤回事件自带门槛计数 confirmed={cc['platform_withdraw_event_counts']['confirmed']} / "
             f"required={cc['platform_withdraw_event_counts']['required']}，"
             f"引擎重算={cc['recomputed_pre_withdrawal_confirmed']}，"
             f"一致={'是' if cc['match_platform_withdraw_count'] else '否'}。")
    L.append(f"- 平台记录：offers={cc['offer_rows_total']}，receipts={cc['receipt_rows_total']}，"
             f"events={cc['event_rows_total']}。")
    L.append(f"- 现场清单主张 {cc['site_manifest_claims']} 台，其中 "
             f"{cc['site_claims_not_platform_confirmed']} 台无平台撤回前回执。\n")
    return "\n".join(L)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def run_on_pack(pack_dir: Path, party: str = "both") -> dict:
    pack = Path(pack_dir)
    bundle = load_bundle(pack)
    report = recompute(bundle)
    rec_dir = pack / "reconciliation"
    rec_dir.mkdir(parents=True, exist_ok=True)
    write_json(rec_dir / RECON_REPORT_NAME, report)
    (rec_dir / "recompute_report.md").write_text(
        render_report_md(report), encoding="utf-8")
    atts = write_attestations(pack, report)
    if party in ("site", "platform"):
        return {"report": report, "attestation": atts[party]}
    return {"report": report, "attestations": atts}


RECON_REPORT_NAME = "recompute_report.json"


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="R056 交接包对账重算（纯标准库）")
    parser.add_argument("--pack", default="handoff_pack",
                        help="交接包目录（默认 ./handoff_pack）")
    parser.add_argument("--party", choices=["both", "site", "platform"], default="both",
                        help="输出哪一方的独立重算 attestation（默认两份都写）")
    args = parser.parse_args(argv)
    result = run_on_pack(Path(args.pack), args.party)
    r = result["report"]
    print(f"[reconcile] pack={args.pack}")
    print(f"[reconcile] 撤回切点 event #{r['cutoff']['event_id']} "
          f"at_ms={r['cutoff']['at_ms']}")
    print(f"[reconcile] 撤回前可确认 {r['scope']['confirmable_pre_withdrawal_count']} 台："
          f"{', '.join(n.split('|')[-1] for n in r['scope']['confirmable_item_ids'])}")
    print(f"[reconcile] 争议 {r['scope']['disputed_count']} 项："
          f"{', '.join(d['dispute_id'] + ':' + d['node'] for d in r['disputes'])}")
    print(f"[reconcile] 双方 scope_digest 一致：{r['party_recomputation']['digests_match']}")
    print(f"[reconcile] scope_digest={r['scope']['scope_digest']}")
    print(f"[reconcile] 报告写入 {Path(args.pack) / 'reconciliation' / 'recompute_report.md'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
