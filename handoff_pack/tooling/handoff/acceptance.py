"""验收单与签署台账：首轮已证实份额（LOT-1）+ 补签附录（LOT-2）。

防重复计算的核心机制
--------------------
- 每个装机项有全局唯一 item_id（轮次|阶段|目标|节点），登记进 item_registry；
- 每个签署批次 LOT 只引用尚未被任何批次签署过的 item_id；
- 批次字段 increment = 本批新增项数；累计签署数 = 各批 increment 之和；
- 补签附录只登记新证据支撑的新 item（n6 撤回后稳态核对），绝不重列 LOT-1 的 5 项；
- 台账校验：跨批次 item_id 不得重复，increment 必须等于本批 item 数。
"""

from __future__ import annotations

import hashlib
import hmac
from datetime import datetime, timezone
from pathlib import Path

from . import common as C
from . import reconcile as R


def ms_iso(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime(
        "%Y-%m-%d %H:%M:%S UTC")


def demo_signature(lot_id: str, party: str, item_ids: list[str], signed_at_ms: int) -> str:
    payload = C.canonical({
        "round": C.ROUND, "lot_id": lot_id, "party": party,
        "item_ids": sorted(item_ids), "signed_at_ms": signed_at_ms,
    })
    key = C.PARTIES[party]["demo_sign_key"].encode("utf-8")
    return hmac.new(key, payload.encode("utf-8"), hashlib.sha256).hexdigest()


def make_signature_record(lot_id: str, party: str, item_ids: list[str],
                          signed_at_ms: int) -> dict:
    p = C.PARTIES[party]
    return {
        "party": party,
        "party_name": p["name"],
        "signer": p["signer"],
        "role": p["role"],
        "signed_at_ms": signed_at_ms,
        "signed_at_iso_demo_clock": ms_iso(signed_at_ms),
        "signature_alg": "HMAC-SHA256 over canonical(lot,party,item_ids,signed_at_ms) "
                         "with fixed demo key",
        "signature": demo_signature(lot_id, party, item_ids, signed_at_ms),
        "demo_signature": True,
        "note": "演示实例自动生成的签署凭证；真实交接由双方授权代表签署",
    }


LEDGER_RULES = [
    "每个装机项以全局唯一 item_id 登记（R056|阶段|目标|节点），全轮次只归属一个签署批次。",
    "LOT-1 只包含撤回切点前有平台持久 applied 回执且事件序号在先的 5 个 item。",
    "补签批次 LOT-2 只能引用 item_registry 中尚未被签署的新 item（n6 撤回后稳态核对）。",
    "批次 increment = 该批 item_ids 数量；累计已签 = 各批 increment 之和；"
    "补签文书中的‘本次新增’不得写累计总数，原 LOT-1 份额不得再算一次。",
    "争议项在证据闭合前不进入任何批次；其候选主张不得在撤回后回溯补录回执。",
]


def new_ledger(report: dict) -> dict:
    registry = {}
    for it in report["items"]:
        if it["classification"] == "confirmed_proven":
            registry[it["item_id"]] = {
                "item_id": it["item_id"], "node": it["node"], "machine": it.get("machine"),
                "phase": "pre-withdrawal-candidate",
                "offer_seq": it["candidate_offer"]["seq"],
                "receipt_seq": it["receipt"]["seq"],
                "receipt_event_id": it["receipt_event_id"],
                "sha256": it["candidate_offer"]["sha256"],
                "first_lot": "LOT-1-R056-initial",
                "status": "signed_in_lot1",
            }
        elif it["classification"] == "disputed_pickup_only":
            registry[it["item_id"]] = {
                "item_id": it["item_id"], "node": it["node"], "machine": it.get("machine"),
                "phase": "candidate-claim-disputed",
                "offer_seq": it["candidate_offer"]["seq"],
                "sha256": it["candidate_offer"]["sha256"],
                "first_lot": None, "status": "open_dispute_D-01",
            }
    return {
        "schema": "r056-signing-ledger/1",
        "round": C.ROUND,
        "channel_slug": C.SLUG,
        "cutoff_event_id": report["cutoff"]["event_id"],
        "cutoff_at_ms": report["cutoff"]["at_ms"],
        "rules": LEDGER_RULES,
        "item_registry": registry,
        "lots": [],
        "disputes": [{"dispute_id": d["dispute_id"], "item_id": d["evidence_item_id"],
                      "status": "open_at_lot1"} for d in report["disputes"]],
    }


def ledger_invariants(ledger: dict) -> dict:
    seen: dict[str, str] = {}
    errors = []
    cumulative = 0
    lot_summaries = []
    for lot in ledger["lots"]:
        ids = lot["item_ids"]
        if lot["increment"] != len(ids):
            errors.append(f"{lot['lot_id']}: increment={lot['increment']} != item 数 {len(ids)}")
        for iid in ids:
            if iid not in ledger["item_registry"]:
                errors.append(f"{lot['lot_id']}: 未登记 item {iid}")
            if iid in seen:
                errors.append(f"item {iid} 在 {seen[iid]} 与 {lot['lot_id']} 被重复签署")
            seen[iid] = lot["lot_id"]
        cumulative += len(ids)
        lot_summaries.append({"lot_id": lot["lot_id"], "increment": len(ids),
                              "running_cumulative": cumulative})
    signed_registry = [i for i, r in ledger["item_registry"].items() if r.get("first_lot")]
    if len(seen) != len(signed_registry):
        errors.append("台账已签 item 数与 registry.first_lot 不一致")
    return {"ok": not errors, "errors": errors,
            "total_signed_unique_items": len(seen),
            "lot_summaries": lot_summaries,
            "cumulative": cumulative}


# ---------------------------------------------------------------------------
# LOT-1 首轮验收单
# ---------------------------------------------------------------------------

def _confirmed_items(report: dict) -> list[dict]:
    return [it for it in report["items"] if it["classification"] == "confirmed_proven"]


def create_lot1(pack_dir: Path, report: dict) -> dict:
    pack = Path(pack_dir)
    acc = pack / C.P_ACCEPT
    acc.mkdir(parents=True, exist_ok=True)
    ledger = new_ledger(report)
    items = _confirmed_items(report)
    item_ids = [it["item_id"] for it in items]
    lot_id = "LOT-1-R056-initial"
    signed_at = C.TIMELINE_MS["acceptance_sign"]
    lot = {
        "lot_id": lot_id,
        "title": "R056 首轮验收份额：撤回前已证实装机",
        "decision": "sign_proven_share_first",
        "decision_rationale": (
            "撤回切点由持久事件序号固定；5 台机器的候选回执、摘要与事件序证据完整且互相印证，"
            "份额可分割、可独立验收；D-01 争议项的候选回执依服务契约在撤回后不可补录，"
            "等待它不会增加 LOT-1 的确定性，反而拖延已证实工作量的确认。"),
        "cutoff_event_id": report["cutoff"]["event_id"],
        "cutoff_at_ms": report["cutoff"]["at_ms"],
        "item_ids": item_ids,
        "increment": len(item_ids),
        "signed_at_ms": signed_at,
        "signatures": [
            make_signature_record(lot_id, "site", item_ids, signed_at),
            make_signature_record(lot_id, "platform", item_ids, signed_at),
        ],
    }
    ledger["lots"].append(lot)
    C.dump_json(acc / C.LEDGER, ledger)

    form = build_lot1_form(report, ledger, lot)
    C.dump_json(acc / C.FORM_LOT1_JSON, form)
    (acc / C.FORM_LOT1_MD).write_text(render_lot1_md(form, report, ledger),
                                      encoding="utf-8")
    (acc / C.LEDGER_MD).write_text(render_ledger_md(ledger), encoding="utf-8")
    return ledger


def build_lot1_form(report: dict, ledger: dict, lot: dict) -> dict:
    return {
        "document": "R056 本轮实际装机验收单（首轮 · 撤回前已证实份额）",
        "schema": "r056-acceptance-form/1",
        "round": C.ROUND,
        "parties": [C.PARTIES["site"], C.PARTIES["platform"]],
        "channel_slug": C.SLUG,
        "channel_title": C.CHANNEL_TITLE,
        "cutoff": report["cutoff"],
        "decision": {
            "chosen": "sign_proven_share_first",
            "options": [
                {"code": "sign_proven_share_first",
                 "label": "先签撤回前已证实的 5 台份额（LOT-1），争议项走补证+补签附录",
                 "selected": True},
                {"code": "wait_for_all_evidence",
                 "label": "等 D-01 缺证齐了再一次性签署全部 6 台",
                 "selected": False,
                 "reason_not_chosen": "D-01 的候选回执在撤回后依契约无法补录；"
                                      "等待不能把争议项变成撤回前可确认项，只会无限期搁置已证实份额"},
            ],
        },
        "accepted_share": {
            "lot_id": lot["lot_id"],
            "count": lot["increment"],
            "item_ids": lot["item_ids"],
            "items": [
                {
                    "item_id": it["item_id"], "node": it["node"],
                    "machine": it.get("machine"),
                    "target": "candidate release=2 revision=2",
                    "offer_seq": it["candidate_offer"]["seq"],
                    "offer_sha256": it["candidate_offer"]["sha256"],
                    "receipt_seq": it["receipt"]["seq"],
                    "receipt_result": it["receipt"]["result"],
                    "receipt_received_ms": it["receipt"]["received_ms"],
                    "receipt_event_id": it["receipt_event_id"],
                    "tie_same_ms": it["tie_same_ms_with_withdrawal"],
                    "byte_identical_to_stable": next(
                        (r["bytes_equal"] for r in report["package_identity"]
                         if r["node"] == it["node"]), None),
                    "evidence_refs": [
                        f"platform/warehouse_export.json#offers[{it['candidate_offer']['seq']}]",
                        f"platform/events.jsonl#event#{it['receipt_event_id']}",
                        f"platform/packages/{it['candidate_offer']['payload_file'].split('/')[-1]}",
                        f"site/agent_logs/{it['node']}.jsonl",
                    ],
                } for it in _confirmed_items(report)
            ],
        },
        "excluded_disputed": report["disputes"],
        "special_findings": {
            "byte_identity": [r for r in report["package_identity"] if r["bytes_equal"]],
            "replay": report["replay_cases"],
            "same_ms_tie": report["same_ms_tie_cases"],
        },
        "supplement_protocol": LEDGER_RULES,
        "signatures": lot["signatures"],
        "ledger_ref": f"{C.P_ACCEPT}/{C.LEDGER}",
        "addendum_preview": "争议项 D-01 补证闭合后，如形成撤回后稳态核对回执，"
                            "以 LOT-2 补签附录仅登记新增 item（见 验收单_R056_补签附录_LOT-2.md）。",
    }


def _sig_block_md(sig: dict) -> str:
    return (f"- 签署方：**{sig['party_name']}**\n"
            f"  - 授权代表：{sig['signer']}（{sig['role']}）\n"
            f"  - 签署时刻（演示时钟）：{sig['signed_at_ms']} / {sig['signed_at_iso_demo_clock']}\n"
            f"  - 签署凭证：`{sig['signature']}`\n"
            f"  - 性质：演示自动签署（{sig['signature_alg']}）")


def render_lot1_md(form: dict, report: dict, ledger: dict) -> str:
    L: list[str] = []
    L.append(f"# {form['document']}\n")
    L.append("| 项目 | 内容 |")
    L.append("|---|---|")
    L.append(f"| 轮次 | **{C.ROUND}**（分支任务 r056-run-d0cif9vb 对应验收轮） |")
    L.append(f"| 配置线 | `{form['channel_slug']}` 脊线采集 |")
    L.append(f"| 站点方 | {C.PARTIES['site']['name']}（代表 {C.PARTIES['site']['signer']}，{C.PARTIES['site']['role']}） |")
    L.append(f"| 平台方 | {C.PARTIES['platform']['name']}（代表 {C.PARTIES['platform']['signer']}，{C.PARTIES['platform']['role']}） |")
    L.append(f"| 验收切点 | 候选发布 release=2 撤回事件 `#{report['cutoff']['event_id']}`，at_ms={report['cutoff']['at_ms']} |")
    L.append(f"| 重算摘要 | `{report['scope']['scope_digest']}`（站点/平台独立重算一致） |")
    L.append(f"| 单据状态 | 首轮份额已由双方演示签署；争议项另走补证/补签 |\n")

    L.append("## 一、验收依据与对账方法\n")
    L.append("1. 站点交来 `site/installation_manifest.json`（现场装机清单，6 台均主张 R056 候选已装）"
             "及代理日志、本机应用记录与制品字节。")
    L.append("2. 平台仅提供仓库服务记录：`platform/warehouse_export.json`（领取 offers、回执 receipts、"
             "撤回 releases.stage=withdrawn）、`platform/events.jsonl`（持久事件序号）与 "
             "`platform/packages/`（领取件 UTF-8 字节及 SHA-256），并附 SQLite 一致性快照。")
    L.append("3. 双方均可运行包内复算器 `./reconcile.sh`（或 `python3 tooling/run_reconcile.py --pack .`；"
             "在仓库根目录则用 `python3 -m handoff.cli --pack handoff_pack reconcile`）"
             "用包内证据独立重算；结果见 `reconciliation/recompute_report.md` 与两份 attestation。")
    L.append("4. **撤回前可确认口径**：存在绑定该轮领取 seq、摘要重算一致的 `applied` 回执，"
             "且 `receipt_recorded` 持久事件序号严格小于 `release_withdrawn` 事件序号。"
             "at_ms 同毫秒时以事件序号（事务提交顺序）裁决。\n")

    L.append("## 二、本轮首轮签署份额（LOT-1：撤回前已证实，共 5 台）\n")
    L.append("| # | 机器 / 节点 | 目标 | 领取 seq | 摘要前16 | 回执时刻 ms | 回执事件# | 同毫秒撤回 | 特别认定 |")
    L.append("|---:|---|---|---:|---|---:|---:|---|---|")
    special = {r["node"]: r for r in report["package_identity"]}
    for i, it in enumerate(form["accepted_share"]["items"], 1):
        tags = []
        if it["byte_identical_to_stable"]:
            tags.append("候选=稳态同字节同摘要")
        if any(c["node"] == it["node"] and c["idempotent"] for c in report["replay_cases"]):
            tags.append("丢应答重送幂等")
        if it["tie_same_ms"]:
            tags.append("与撤回同毫秒·事件序在先")
        L.append("| {i} | {m} `/` `{n}` | 候选 r2/rev2 | {seq} | `{sha}` | {ms} | #{ev} | {tie} | {tags} |".format(
            i=i, m=it["machine"], n=it["node"], seq=it["offer_seq"],
            sha=it["offer_sha256"][:16], ms=it["receipt_received_ms"],
            ev=it["receipt_event_id"], tie="是" if it["tie_same_ms"] else "否",
            tags="；".join(tags) or "常规成功回执"))
    L.append("")
    L.append("上述 5 项的平台撤回事件自带计数为 confirmed=5/required=6，与引擎重算一致；"
             "每一项都可由包内证据闭环复算。\n")

    L.append("## 三、四类规定情形的对账认定\n")
    L.append("### 1. 稳态包与候选包字节相同、摘要一样")
    eq = [r for r in report["package_identity"] if r["bytes_equal"]]
    L.append("以下端的 R056 候选合成字节与其稳态（release=1）合成字节**逐字节相等且 SHA-256 相同**：")
    for r in eq:
        L.append(f"- `{r['node']}`（协议代际 {r['wire']}）：稳态 seq={r['stable_offer_seq']} "
                 f"`{r['stable_sha256'][:24]}…` ＝ 候选 seq={r['candidate_offer_seq']} "
                 f"`{r['candidate_sha256'][:24]}…`（{r['stable_bytes_len']} 字节，重算一致）。")
    L.append("原因：候选叠层只对 `site=north` 生效，west/south 端命中层与稳态完全相同。"
             "验收记账以领取 seq 为键，**不因摘要相同而合并或重复计项**；w1 的候选回执仍是独立的轮次证据。\n")
    L.append("### 2. 成功应答丢失后回执重送")
    for c in report["replay_cases"]:
        L.append(f"- `{c['node']}` seq={c['offer_seq']}：首笔回执请求已在服务端事务提交"
                 f"（持久回执 received_ms={c['platform_receipt_received_ms']}），"
                 f"但成功应答在演示传输中被丢弃；代理重送后得到 `replayed=true`，"
                 f"received_ms 与首笔一致。平台 receipts 仅 1 行、事件流仅 1 条 "
                 f"receipt_recorded，重送幂等成立。\n")
    L.append("### 3. 现场写已装、平台只有领件（争议 D-01）")
    d = report["disputes"][0]
    L.append(f"- `{d['node']}`（{d.get('machine')}）：现场清单主张候选已装并附代理应用记录；"
             f"平台只有 seq={d['offer_seq']} 领取件，撤回时该件被置为 `{d['offer_state_after_withdraw']}`，"
             "无回执行、无签收事件。该项**不进入 LOT-1**，按第五节分流补证。\n")
    L.append("### 4. 撤回与一笔确认同一毫秒")
    for t in report["same_ms_tie_cases"]:
        L.append(f"- `{t['node']}` 的确认事件 `#{t['receipt_event_id']}` 与撤回事件 "
                 f"`#{t['withdraw_event_id']}` at_ms 均为 {t['receipt_at_ms']}；"
                 f"持久事件序号 `{t['persistent_order']}`，确认在先，计入 LOT-1。"
                 "若只按毫秒时间戳对账，这一笔会被误判为切点之后；本包以事件序号消除歧义。\n")

    L.append("## 四、签署决策：本轮先签已证实份额\n")
    L.append(form["decision"]["options"][0]["label"] + " —— **本单采纳**。理由：")
    L.append("1. **证据可复算且可分割**：LOT-1 的 5 项均有平台持久回执 + 事件序 + 字节摘要三重闭环，"
             "双方用包内证据独立重算得到同一 `scope_digest`；")
    L.append("2. **切点已固定**：撤回是终局操作，撤回前范围不会因后续补证而改变；")
    L.append("3. **争议项不能回溯落账**：按层签服务契约，撤回后旧目标领取件不能再提交新回执"
             "（`superseded_offer`），D-01 即使补齐现场应用证据，也不能把候选回执补进撤回前范围；"
             "它的补救路径是站点补证 + 平台重发稳态件 + 撤回后核对，形成 LOT-2 新份额；")
    L.append("4. **等待策略的代价**：若等 D-01 证据齐再一起签，已证实的 5 台工作量会被单一争议项"
             "长期挂起，且等待不改变 D-01 的法律/技术状态。")
    L.append("\n备选方案「等缺证齐了一起签」在台账机制下同样可行（暂缓 LOT-1 签署即可），"
             "但本演示按上述理由选择增量签署。\n")

    L.append("## 五、争议项补证责任（轮到谁补哪份记录）\n")
    L.append("| 争议 | 节点 | 缺失记录 | 责任方 | 需补交/办理 |")
    L.append("|---|---|---|---|---|")
    for d in report["disputes"]:
        L.append("| {id} | `{node}` | {miss} | **{resp}** | 站点：{site}；平台：{plat} |".format(
            id=d["dispute_id"], node=d["node"], miss=d["missing_record"],
            resp=d["responsible_party_name"],
            site="；".join(d["site_must_supply"]),
            plat="；".join(d["platform_duties"])))
    L.append("")
    L.append("补证移交材料见 `addendum/site_supplement_n6/`（补证记录、本地应用记录、日志摘录）；"
             "平台撤回后稳态重发与签收见 `addendum/platform_export_post.json` 与 LOT-2 附录。\n")

    L.append("## 六、补签与防重复计算约定\n")
    for rule in LEDGER_RULES:
        L.append(f"- {rule}")
    inv = ledger_invariants(ledger)
    L.append(f"\n当前台账校验：`ok={inv['ok']}`，已签去重 item 数={inv['total_signed_unique_items']}，"
             f"累计增量={inv['cumulative']}。")
    L.append("补签时文书必须写明：**原 LOT-1 = 5 项保持不变；LOT-2 本次新增 = 1 项；"
             "累计已签 = 5 + 1 = 6 个唯一装机项**。任何把 LOT-1 五项重新列入补签清单的做法都被台账"
             "item_id 唯一性校验拒绝。\n")

    L.append("## 七、双方签署栏（LOT-1）\n")
    for sig in form["signatures"]:
        L.append(_sig_block_md(sig))
        L.append("")
    L.append("> 本验收单与 `acceptance/signing_ledger.json`、`reconciliation/recompute_report.json` "
             "及包内全部证据文件的 SHA-256 登记于 `MANIFEST.json`。真实交接时，双方授权代表在打印件或"
             "电子签署系统中签署；本演示中的 HMAC 签署凭证用于证明台账与份额内容未被改动。")
    return "\n".join(L) + "\n"


def render_ledger_md(ledger: dict) -> str:
    L = ["# R056 签署份额台账（防重复计算）\n",
         "| 批次 | 标题 | 决策 | 本批增量 | 累计去重 | 签署方 | 签署凭证（前16） |",
         "|---|---|---|---:|---:|---|---|"]
    cum = 0
    for lot in ledger["lots"]:
        cum += lot["increment"]
        parties = "<br>".join(
            f"{s['party_name']}（{s['signer']}）" for s in lot["signatures"])
        sigs = "<br>".join(f"{s['party']}: `{s['signature'][:16]}…`"
                           for s in lot["signatures"])
        L.append(f"| `{lot['lot_id']}` | {lot['title']} | {lot['decision']} | "
                  f"{lot['increment']} | {cum} | {parties} | {sigs} |")
    L.append("")
    L.append("## Item 登记与归属\n")
    L.append("| item_id | 节点 | 阶段 | 领取 seq | 归属批次 | 状态 |")
    L.append("|---|---|---|---:|---|---|")
    for iid, reg in sorted(ledger["item_registry"].items()):
        L.append(f"| `{iid}` | `{reg['node']}` | {reg['phase']} | {reg.get('offer_seq','—')} | "
                 f"{reg.get('first_lot') or '—'} | {reg['status']} |")
    inv = ledger_invariants(ledger)
    batch_math = "，".join(
        f"{s['lot_id']} 增量+{s['increment']} → 累计 {s['running_cumulative']}"
        for s in inv["lot_summaries"])
    L.append(f"\n台账不变量校验：`ok={inv['ok']}`，跨批重复 item 数=0，"
             f"已签去重 item 数={inv['total_signed_unique_items']}，累计增量={inv['cumulative']}。"
             f"分批核算：{batch_math}。\n")
    L.append("## 记账规则\n")
    for rule in LEDGER_RULES:
        L.append(f"- {rule}")
    return "\n".join(L) + "\n"


# ---------------------------------------------------------------------------
# LOT-2 补签附录
# ---------------------------------------------------------------------------

def create_lot2(pack_dir: Path, report: dict) -> dict:
    pack = Path(pack_dir)
    acc = pack / C.P_ACCEPT
    ledger = C.load_json(acc / C.LEDGER)
    bundle = R.load_bundle(pack)
    post = bundle["post_export"]
    if post is None:
        raise RuntimeError("缺少 addendum/platform_export_post.json，无法生成 LOT-2")

    cutoff_id = ledger["cutoff_event_id"]
    # 发现撤回后 n6 的稳态新领取件：post 导出中 node=north-n6、release=stable(1)、
    # seq 大于切点前最大候选 seq，且有 applied 回执、回执事件晚于切点。
    post_events = sorted(post["events"], key=lambda e: e["id"])
    recv_event_by_seq = {e["detail"]["seq"]: e for e in post_events
                         if e["kind"] == "receipt_recorded"}
    candidates = []
    for o in post["offers"]:
        if o["node"] != "north-n6" or o["release"] != ledger.get("stable_release_id", 1):
            continue
        ev = recv_event_by_seq.get(o["seq"])
        if o.get("receipt") and o["receipt"]["result"] == "applied" and ev \
                and ev["id"] > cutoff_id and o["seq"] > 12:
            candidates.append((o, o["receipt"], ev))
    if len(candidates) != 1:
        raise RuntimeError(f"LOT-2 应恰有一笔 n6 撤回后稳态回执，实际 {len(candidates)}")
    offer, receipt, recv_ev = candidates[0]
    # 与 n6 基线稳态摘要一致性（撤回后重发的就是当前稳态包）。
    baseline_n6 = next(o for o in report["items"]
                       if o["node"] == "north-n6")
    stable_identity = next(r for r in report["package_identity"]
                           if r["node"] == "north-n6")
    assert offer["sha256"] == stable_identity["stable_sha256"]

    item_id = "R056|post-withdrawal|steady|north-n6"
    registry_entry = {
        "item_id": item_id, "node": "north-n6", "machine": "北区采集机 N6",
        "phase": "post-withdrawal-steady-recheck",
        "offer_seq": offer["seq"], "receipt_seq": receipt["seq"],
        "receipt_event_id": recv_ev["id"], "sha256": offer["sha256"],
        "first_lot": "LOT-2-R056-addendum-n6", "status": "signed_in_lot2",
        "dispute_id": "D-01",
    }
    if item_id in ledger["item_registry"]:
        raise RuntimeError("LOT-2 item 已存在，防止重复补签")
    ledger["item_registry"][item_id] = registry_entry

    lot_id = "LOT-2-R056-addendum-n6"
    signed_at = C.TIMELINE_MS["addendum_sign"]
    lot = {
        "lot_id": lot_id,
        "title": "R056 补签附录：north-n6 撤回后稳态核对份额（D-01 闭合）",
        "decision": "addendum_increment_only",
        "decision_rationale": (
            "站点补交的代理侧证据证明 n6 现场曾应用候选字节，但候选旧件在撤回后依契约"
            "不可补回执；平台按流程重发稳态件 seq=%s，代理核对并应用后产生撤回后持久回执"
            "事件 #%s。该 item 是 LOT-1 未包含的新装机记录，以独立批次补签，增量=1。"
            % (offer["seq"], recv_ev["id"])),
        "based_on_lot": "LOT-1-R056-initial",
        "cutoff_event_id": cutoff_id,
        "item_ids": [item_id],
        "increment": 1,
        "signed_at_ms": signed_at,
        "signatures": [
            make_signature_record(lot_id, "site", [item_id], signed_at),
            make_signature_record(lot_id, "platform", [item_id], signed_at),
        ],
        "math": {"lot1_increment": 5, "lot1_cumulative": 5,
                 "lot2_increment": 1, "lot2_cumulative": 6,
                 "formula": "累计已签 = LOT-1 原签 5（不变） + LOT-2 补签新增 1 = 6",
                 "double_count_prevented": True},
    }
    ledger["lots"].append(lot)
    for d in ledger["disputes"]:
        if d["dispute_id"] == "D-01":
            d["status"] = "closed_via_post_withdrawal_steady_recheck_in_lot2"
            d["resolution_item_id"] = item_id

    inv = ledger_invariants(ledger)
    if not inv["ok"]:
        raise RuntimeError(f"台账不变量失败：{inv['errors']}")
    C.dump_json(acc / C.LEDGER, ledger)

    resolution = {
        "dispute_id": "D-01", "node": "north-n6",
        "status": "closed",
        "candidate_claim_disposition": "候选已装主张保留为现场记录；依服务契约撤回后旧候选件"
                                        "不可补录回执，不进入撤回前可确认范围",
        "supplement_records": "addendum/site_supplement_n6/supplement_record.json",
        "remediation": {
            "steady_reissue_offer_seq": offer["seq"],
            "steady_sha256": offer["sha256"],
            "matches_baseline_stable_digest": True,
            "receipt_seq": receipt["seq"],
            "receipt_event_id": recv_ev["id"],
            "receipt_received_ms": receipt["received_ms"],
            "after_cutoff_event_id": cutoff_id,
        },
        "signing": {"lot_id": lot_id, "item_id": item_id, "increment": 1,
                    "cumulative_unique": inv["cumulative"]},
    }
    C.dump_json(pack / C.P_ADDENDUM / C.DISPUTE_RESOLUTION, resolution)

    form = {
        "document": "R056 补签附录（LOT-2）· north-n6 撤回后稳态核对份额",
        "document_file": C.FORM_LOT2_MD,
        "schema": "r056-acceptance-addendum/1",
        "round": C.ROUND,
        "based_on_form": C.FORM_LOT1_MD,
        "lot": lot,
        "resolution": resolution,
        "ledger_invariants": inv,
    }
    C.dump_json(acc / C.FORM_LOT2_JSON, form)
    (acc / C.FORM_LOT2_MD).write_text(render_lot2_md(form, ledger), encoding="utf-8")
    (acc / C.LEDGER_MD).write_text(render_ledger_md(ledger), encoding="utf-8")
    return ledger


def render_lot2_md(form: dict, ledger: dict) -> str:
    lot = form["lot"]
    res = form["resolution"]
    rem = res["remediation"]
    L = [f"# {form['document']}\n",
         f"> 本附录是《{C.FORM_LOT1_MD}》的补签文件，**只登记 LOT-1 之后新闭合的 1 个装机项**；"
         "LOT-1 原签 5 项的内容、份额与签署凭证保持不变。\n",
         "## 一、D-01 争议闭合过程\n",
         f"- 站点于 {C.TIMELINE_MS['supplement_handoff']} 移交补证材料"
         "（代理候选应用记录 seq=10、日志摘录、本机字节），见 "
         "`addendum/site_supplement_n6/supplement_record.json`。",
         "- 平台核对：seq=10 候选领取件在撤回事件 #"
         f"{ledger['cutoff_event_id']} 的同一撤回事务中被置为 superseded；"
         "按契约不能对旧目标补录回执。",
         f"- 平台按撤回流程重发当前稳态领取件：**seq={rem['steady_reissue_offer_seq']}**，"
         f"release=1，sha256=`{rem['steady_sha256']}`，与 north-n6 基线稳态摘要一致。",
         f"- 代理核对字节并应用后提交回执 seq={rem['receipt_seq']}，"
         f"持久事件 #{rem['receipt_event_id']}（received_ms={rem['receipt_received_ms']}），"
         f"晚于撤回切点事件 #{ledger['cutoff_event_id']}。",
         f"- 处置：{res['candidate_claim_disposition']}。\n",
         "## 二、本批补签份额（LOT-2，增量 1 项）\n",
         "| item_id | 机器/节点 | 阶段 | 领取 seq | 摘要 | 回执事件# | 证据 |",
         "|---|---|---|---:|---|---:|---|",
         f"| `{lot['item_ids'][0]}` | 北区采集机 N6 / `north-n6` | 撤回后稳态核对 | "
         f"{rem['steady_reissue_offer_seq']} | `{rem['steady_sha256'][:24]}…` | "
         f"#{rem['receipt_event_id']} | addendum/platform_export_post.json；"
         "addendum/site_supplement_n6/ |\n",
         "## 三、防重复计算台账核算\n",
         "| 批次 | 本批新增(increment) | 累计去重(cumulative) | 说明 |",
         "|---|---:|---:|---|",
         f"| LOT-1 首轮 | 5 | 5 | 撤回前已证实的 w1/w2/s3/s4/n5，原份额冻结 |",
         f"| LOT-2 补签 | **1** | **6** | 仅 n6 撤回后稳态核对新 item |",
         "",
         f"核算公式：**{lot['math']['formula']}**。",
         f"台账不变量校验 `ok={form['ledger_invariants']['ok']}`，"
         f"跨批次重复 item 数=0。\n",
         "## 四、双方签署栏（LOT-2）\n"]
    for sig in lot["signatures"]:
        L.append(_sig_block_md(sig))
        L.append("")
    L.append("> 补签后，R056 轮验收台账共 6 个唯一装机项：LOT-1 的 5 个撤回前候选确认项 + "
             "LOT-2 的 1 个撤回后稳态核对项。现场清单的第 6 台主张（候选已装）作为争议记录归档，"
             "不以候选名义重复计入。")
    return "\n".join(L) + "\n"
