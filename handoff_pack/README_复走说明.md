# R056 对账交接包 · 复走说明

本包由 `/workspace/handoff/` 工具在演示实例上生成。环境要求：Python 3.11+（标准库 + 仓库内 mantlecut 包）。所有时间戳为固定演示时钟，全新构建应得到逐字节一致的证据与报告。

## 一键完整复走（在仓库根目录 /workspace）

```sh
./run_handoff.sh
```
该脚本依次执行：
1. `python3 -m handoff.cli all`：重建演示实例（临时状态在 `handoff_work/`）、编排四类情形、导出两边材料、重算、生成 LOT-1 验收单与 LOT-2 补签；
2. `python3 -m handoff.cli verify`：校验 MANIFEST 摘要与台账不变量、在临时目录干净重建并逐字节比对、用包内 `tooling/` 副本独立复算并比对 scope_digest。

也可分步（在仓库根目录 /workspace）：
```sh
python3 -m handoff.cli all                 # 重建演示实例并生成完整交接包
python3 -m handoff.cli reconcile           # 只对 handoff_pack/ 重算
python3 -m handoff.cli check              # 只校验 MANIFEST 与 33 项不变量
python3 -m handoff.cli verify             # 全量校验 + 干净重建比对 + 包内复算
python3 -m handoff.cli --pack <包目录> reconcile   # 对指定包重算（--pack 在子命令前）
```

## 只用本包复算结论（不需要 mantlecut）

```sh
./reconcile.sh                 # 等价 python3 tooling/run_reconcile.py --pack .
./reconcile.sh --party site    # 站点方视角 attestation
./reconcile.sh --party platform
```
产物：`reconciliation/recompute_report.md`（人读）、`recompute_report.json`（机读）、`attestation_site.json` 与 `attestation_platform.json`（双方独立重算凭证）。

## 复走断言（verify 会强制检查）

- 撤回前可确认恰为 5 台：west-w1、west-w2、south-s3、south-s4、north-n5；north-n6 为 D-01 争议。
- south-s3 回执事件与撤回事件同 at_ms，但事件 id 更小 → 计入；
- west-w2 平台仅 1 条回执，重送响应 replayed=true 且 received_ms 不变；
- west-w1 稳态 seq=1 与候选 seq=7 制品字节/摘要完全相同；
- 站点方与平台方 scope_digest 相同；
- 台账跨批无重复 item：LOT-1 increment=5、LOT-2 increment=1、累计 6；
- MANIFEST 中每个文件 SHA-256 与实际一致；干净重建产物逐字节一致（SQLite 快照按逻辑校验）。

## 重要口径

演示凭据 `r056-demo-key-<node>` 仅用于本机回环演示；包内不含任何真实凭据。验收单中的 HMAC 签署凭证为演示自动签署；真实交接以双方授权代表签署为准。
