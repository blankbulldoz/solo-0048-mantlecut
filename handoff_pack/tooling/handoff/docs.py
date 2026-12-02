"""交接包内中文说明文档的渲染（内容全部来自确定性产物，可逐字节复现）。"""

from __future__ import annotations

from pathlib import Path

from . import common as C


def write_site_manifest_md(pack: Path) -> None:
    manifest = C.load_json(pack / C.P_SITE / C.SITE_MANIFEST)
    L = ["# 现场装机清单（站点方交来）\n",
         f"- 轮次：{manifest['round']}　渠道：`{manifest['channel_slug']}`",
         f"- 提交方：{manifest['submitted_by']['name']}（{manifest['submitted_by']['role']}）",
         f"- 提交时刻（演示时钟）：{manifest['submitted_at_ms']}",
         f"- 主张范围：{manifest['claim_scope']}\n",
         "| 机器 | 节点 | 协议 | 主张目标 | 领取 seq | 主张摘要前16 | 应用时刻 ms | 主张 | 本地证据 |",
         "|---|---|---:|---|---:|---|---:|---|---|"]
    for it in manifest["items"]:
        ev = it["local_evidence"]
        L.append("| {m} | `{n}` | {w} | 候选 r{rel}/rev{rev} | {seq} | `{sha}` | {t} | {claim} | "
                 "`{log}` |".format(
            m=it["machine"], n=it["node"], w=it["wire"], rel=it["claimed_release"],
            rev=it["claimed_revision"], seq=it["claimed_offer_seq"],
            sha=it["claimed_sha256"][:16], t=it["installed_at_ms"],
            claim=it["claim"], log=ev["agent_log"]))
    L.append("")
    L.append("> 本清单是站点主张；平台仓库记录的逐项对账见 "
             "`../reconciliation/recompute_report.md`。其中 north-n6 一项平台仅有领取记录，"
             "列为争议 D-01。")
    (pack / C.P_SITE / "装机清单_现场提交.md").write_text("\n".join(L) + "\n",
                                                            encoding="utf-8")


def write_handoff_notes(pack: Path, build_info: dict, report: dict,
                        ledger: dict) -> None:
    a = build_info["anchors"]
    tie = report["same_ms_tie_cases"][0]
    replay = report["replay_cases"][0]
    ident = [r for r in report["package_identity"] if r["bytes_equal"]]
    L: list[str] = []
    L.append("# R056 对账交接包 · 交接说明\n")
    L.append("本包是**站点（脊线现场站）与平台（层签仓库服务）共同完成 R056 轮实际装机验收**的"
             "可复走证据交接包。所有材料由同一套演示实例脚本生成：真实启动 mantlecut HTTP 服务、"
             "真实写入 SQLite 状态库、真实走领取/回执/撤回事务，再从状态库导出双方材料。\n")

    L.append("## 1. 这一轮发生了什么（演示脚本）\n")
    L.append(f"- 配置线 `{C.SLUG}`：先有稳态修订 #1（R055 基线，发布 #1 已全体确认并切稳）；"
             "R056 候选修订 #2（北区批量窗口）封存后以 100% 席位启动发布 #2，冻结 6 台机器。")
    L.append(f"- 时间线使用固定演示时钟（基准 {C.CLOCK_BASE_MS} ms），关键切点："
             f"R2 启动 {C.TIMELINE_MS['r2_start']}；撤回 {C.TIMELINE_MS['withdraw_tie']}；"
             f"现场清单提交 {C.TIMELINE_MS['manifest_submitted']}；"
             f"LOT-1 签署 {C.TIMELINE_MS['acceptance_sign']}；LOT-2 签署 "
             f"{C.TIMELINE_MS['addendum_sign']}。")
    L.append("- 六台机器的结局：")
    for it in report["items"]:
        co = it.get("candidate_offer") or {}
        L.append(f"  - `{it['node']}`（{it.get('machine')}）：{it['classification']}；"
                 f"候选 seq={co.get('seq')}；{it['reason']}")
    L.append("")

    L.append("## 2. 四个规定情形在证据中的位置\n")
    L.append("1. **稳态与候选包字节相同、摘要一样**："
             + "、".join(f"`{r['node']}`(seq {r['stable_offer_seq']}={r['candidate_offer_seq']})"
                         for r in ident)
             + "。以 `west-w1` 为例：平台 `platform/packages/offer-0001.bin`（稳态）与 "
               "`offer-0007.bin`（候选）字节相同、SHA-256 同为 "
               f"`{ident[0]['stable_sha256']}`；站点侧 `site/local_packages/` 另有同字节副本可交叉比对。")
    w2_event_id = next(it["receipt_event_id"] for it in report["items"]
                       if it["node"] == "west-w2")
    L.append(f"2. **成功应答丢失后回执重送**：`west-w2` 候选 seq={replay['offer_seq']} 首笔回执"
             f"在事件 #{w2_event_id} 落账（received_ms="
             f"{replay['platform_receipt_received_ms']}），应答被演示故障丢弃；重送得到 "
             "`replayed=true` 且 received_ms 不变；平台只有 1 条 receipts 行、1 条回执事件。"
             "证据：`site/agent_logs/west-w2.jsonl`、`platform/warehouse_export.json#receipts`。")
    L.append(f"3. **现场写已装但平台只有领件**：`north-n6` 候选 seq=10 有领取（撤回后置 "
             "superseded），站点清单与代理应用记录主张已装，但平台无回执 → 争议 D-01，"
             "补证责任在站点，平台义务是导出记录并按流程重发稳态件（seq="
             f"{a['post_n6_steady_offer_seq']}，已在 addendum 阶段完成）。")
    L.append(f"4. **撤回与一笔确认同一毫秒**：`south-s3` 回执事件 "
             f"#{tie['receipt_event_id']} 与撤回事件 #{tie['withdraw_event_id']} 的 at_ms "
             f"同为 {tie['receipt_at_ms']}；按持久事件序号 {tie['persistent_order']}，"
             "确认计入撤回前范围。若只比对毫秒时间戳会误判。\n")

    L.append("## 3. 双方如何各自重算\n")
    L.append("- 平台方：只看 `platform/`（导出 JSON、events.jsonl、packages、sqlite 快照）即可重算，"
             "结果写入 `reconciliation/attestation_platform.json`。")
    L.append("- 站点方：用 `site/` 清单与代理日志，加上交接包内随附的 `platform/` 导出交叉核对，"
             "结果写入 `reconciliation/attestation_site.json`。")
    L.append(f"- 两份 attestation 的 `scope_digest` 均为 `{report['scope']['scope_digest']}`，"
             f"digests_match={'是' if report['party_recomputation']['digests_match'] else '否'}；"
             "人读报告见 `reconciliation/recompute_report.md`。")
    L.append("- 包内自带纯标准库复算器：`./reconcile.sh`（等价于 "
             "`python3 tooling/run_reconcile.py --pack .`），无需安装 mantlecut 即可复算结论。\n")

    L.append("## 4. 验收结论与签署安排\n")
    L.append(f"- **撤回前可确认装机范围 = {report['scope']['confirmable_pre_withdrawal_count']} 台**："
             + "、".join(report["scope"]["confirmable_item_ids"]) + "。")
    L.append("- 决策：**先签已证实份额 LOT-1（5 台）**，不等待 D-01；理由与备选方案见 "
             "`acceptance/验收单_R056_首轮已证实份额.md` 第四节。")
    L.append("- D-01 经站点补证与平台稳态重发后，n6 的撤回后稳态核对（seq="
             f"{a['post_n6_steady_offer_seq']}）形成新 item，以 "
             "`acceptance/验收单_R056_补签附录_LOT-2.md` 补签：LOT-1 增量 5 不变，"
             "LOT-2 增量 1，累计唯一装机项 6，台账跨批去重校验通过。")
    L.append("- 防重复计算：`acceptance/signing_ledger.json` 以全局唯一 item_id 归属批次，"
             "补签只登记新 item；任何把 LOT-1 五项再算一次的做法都会被台账校验拒绝"
             "（台账不变量校验结果见 `acceptance/签署台账.md`）。\n")

    L.append("## 5. 包内目录\n")
    L.append("```")
    L.append("handoff_pack/")
    L.append("├── MANIFEST.json                 # 全包文件 SHA-256 清单")
    L.append("├── build_info.json               # 脚本参数、时间线、锚点事件 ID")
    L.append("├── README_复走说明.md            # 如何一键复走与独立复算")
    L.append("├── 00_交接说明.md                # 本文件")
    L.append("├── reconcile.sh                  # 包内独立复算入口（纯标准库）")
    L.append("├── platform/                     # 平台方证据")
    L.append("│   ├── warehouse_export.json    # 渠道/修订/端/发布/席位/领取/回执/事件")
    L.append("│   ├── events.jsonl              # 持久审计事件（id=事件序号）")
    L.append("│   ├── warehouse_state.sqlite3  # 撤回切点 SQLite 一致性快照")
    L.append("│   └── packages/offer-*.bin + SHA256SUMS")
    L.append("├── site/                         # 站点方材料")
    L.append("│   ├── installation_manifest.json / 装机清单_现场提交.md")
    L.append("│   ├── agent_logs/<node>.jsonl  # 代理拉取/核验/应用/回执尝试日志")
    L.append("│   ├── agent_apply/*.json       # 代理本机应用记录")
    L.append("│   └── local_packages/          # 代理保存的制品字节（可与平台逐字节比对）")
    L.append("├── reconciliation/              # 双方重算产物")
    L.append("│   ├── recompute_report.json / .md")
    L.append("│   └── attestation_platform.json / attestation_site.json")
    L.append("├── acceptance/                   # 验收单与签署台账")
    L.append("│   ├── 验收单_R056_首轮已证实份额.md/.json")
    L.append("│   ├── 验收单_R056_补签附录_LOT-2.md/.json")
    L.append("│   ├── signing_ledger.json / 签署台账.md")
    L.append("├── addendum/                     # 补证与 LOT-2 素材")
    L.append("│   ├── dispute_resolution.json")
    L.append("│   ├── platform_export_post.json + events.jsonl + packages/")
    L.append("│   ├── warehouse_state_post_addendum.sqlite3")
    L.append("│   └── site_supplement_n6/")
    L.append("└── tooling/handoff/              # 复算器源码副本（与仓库 handoff/ 同源）")
    L.append("```\n")
    (pack / "00_交接说明.md").write_text("\n".join(L) + "\n", encoding="utf-8")


def write_readme(pack: Path) -> None:
    L = [f"# {C.ROUND} 对账交接包 · 复走说明\n",
         "本包由 `/workspace/handoff/` 工具在演示实例上生成。环境要求：Python 3.11+（标准库 + "
         "仓库内 mantlecut 包）。所有时间戳为固定演示时钟，全新构建应得到逐字节一致的证据与报告。\n",
         "## 一键完整复走（在仓库根目录 /workspace）\n",
         "```sh",
         "./run_handoff.sh",
         "```",
         "该脚本依次执行：",
         "1. `python3 -m handoff.cli all`：重建演示实例（临时状态在 `handoff_work/`）、"
         "编排四类情形、导出两边材料、重算、生成 LOT-1 验收单与 LOT-2 补签；",
         "2. `python3 -m handoff.cli verify`：校验 MANIFEST 摘要与台账不变量、"
         "在临时目录干净重建并逐字节比对、用包内 `tooling/` 副本独立复算并比对 scope_digest。\n",
         "也可分步（在仓库根目录 /workspace）：",
         "```sh",
         "python3 -m handoff.cli all                 # 重建演示实例并生成完整交接包",
         "python3 -m handoff.cli reconcile           # 只对 handoff_pack/ 重算",
         "python3 -m handoff.cli check              # 只校验 MANIFEST 与 33 项不变量",
         "python3 -m handoff.cli verify             # 全量校验 + 干净重建比对 + 包内复算",
         "python3 -m handoff.cli --pack <包目录> reconcile   # 对指定包重算（--pack 在子命令前）",
         "```\n",
         "## 只用本包复算结论（不需要 mantlecut）\n",
         "```sh",
         "./reconcile.sh                 # 等价 python3 tooling/run_reconcile.py --pack .",
         "./reconcile.sh --party site    # 站点方视角 attestation",
         "./reconcile.sh --party platform",
         "```",
         "产物：`reconciliation/recompute_report.md`（人读）、`recompute_report.json`（机读）、"
         "`attestation_site.json` 与 `attestation_platform.json`（双方独立重算凭证）。\n",
         "## 复走断言（verify 会强制检查）\n",
         "- 撤回前可确认恰为 5 台：west-w1、west-w2、south-s3、south-s4、north-n5；north-n6 为 D-01 争议。",
         "- south-s3 回执事件与撤回事件同 at_ms，但事件 id 更小 → 计入；",
         "- west-w2 平台仅 1 条回执，重送响应 replayed=true 且 received_ms 不变；",
         "- west-w1 稳态 seq=1 与候选 seq=7 制品字节/摘要完全相同；",
         "- 站点方与平台方 scope_digest 相同；",
         "- 台账跨批无重复 item：LOT-1 increment=5、LOT-2 increment=1、累计 6；",
         "- MANIFEST 中每个文件 SHA-256 与实际一致；干净重建产物逐字节一致（SQLite 快照按逻辑校验）。\n",
         "## 重要口径\n",
         "演示凭据 `r056-demo-key-<node>` 仅用于本机回环演示；包内不含任何真实凭据。"
         "验收单中的 HMAC 签署凭证为演示自动签署；真实交接以双方授权代表签署为准。"]
    (pack / "README_复走说明.md").write_text("\n".join(L) + "\n", encoding="utf-8")
