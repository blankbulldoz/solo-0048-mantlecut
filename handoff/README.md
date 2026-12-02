# handoff · R056 对账交接包工具

在层签 Mantlecut 演示实例上编排一轮「站点装机清单 × 平台仓库记录」对账，生成可复走的
交接包 `handoff_pack/`，并产出双方可签的验收单与防重复计算的签署台账。

## 一键复走

在仓库根目录执行（仅需 Python 3.11+ 标准库与本仓库 `mantlecut` 包）：

```sh
./run_handoff.sh
```

脚本会清理并重建 `handoff_pack/` 与 `handoff_work/`，依次完成构建、重算、签署、
校验与干净重建逐字节比对。也可以分步：

```sh
python3 -m handoff.cli all       # 构建完整交接包
python3 -m handoff.cli check     # MANIFEST + 33 项业务不变量
python3 -m handoff.cli verify    # 再加干净重建比对与包内复算器测试
python3 -m handoff.cli reconcile # 只重算已有包
```

## 演示场景（固定脚本，确定性产物）

通道 `r056-ridge`，6 台现场机器；稳态修订 #1 / 发布 #1 已全体确认切稳，
R056 候选修订 #2（北区批量窗口）以 100% 席位启动发布 #2 后撤回。固定演示时钟
（毫秒时间线见 `handoff/common.py::TIMELINE_MS`）编排题设四类情形：

| 情形 | 机器 | 证据落点 |
|---|---|---|
| 稳态与候选包字节相同、摘要一样 | `west-w1`（及 west-w2/south-s3/south-s4） | 平台 `packages/offer-0001.bin` 与 `offer-0007.bin` 等；`reconciliation/recompute_report.md` 第 2 节 |
| 成功应答丢失后回执重送 | `west-w2` seq=8 | 原始套接字发出回执后不读应答（服务端已提交），重送 `replayed=true`；`site/agent_logs/west-w2.jsonl` |
| 现场写已装但平台只有领件 | `north-n6` seq=10 | `site/installation_manifest.json` 主张 vs 平台无 receipts；争议 D-01 分流 |
| 撤回与一笔确认同一毫秒 | `south-s3` 回执事件 #38 / 撤回事件 #39，at_ms 均为 1760000131000 | 以 `events.id` 持久序号裁决确认在先 |

结局：撤回前可确认 **5 台**（w1/w2/s3/s4/n5），D-01（n6）由站点补证；
撤回后平台重发稳态件 seq=13 并获回执事件 #41，形成 LOT-2 补签增量 1 项。

## 模块

- `common.py`：轮次常量、时间线、阵容、配置、确定性 JSON/HMAC 助手。
- `scenario.py`：启动真实 `mantlecut` HTTP 服务（回环临时端口），走真实
  领取/回执/撤回事务与 SQLite，生成两边材料。
- `exporting.py`：SQLite 一致性快照（backup API）与平台记录/制品字节导出。
- `reconcile.py`：**纯标准库**重算引擎；包内 `tooling/handoff/` 有同源副本，
  `handoff_pack/reconcile.sh` 可在没有 mantlecut 的环境复算。
- `acceptance.py`：验收单、HMAC 演示签署、签署台账与 LOT-2 补签、台账不变量。
- `docs.py`：包内中文说明渲染。
- `pipeline.py`：全流程编排与 `MANIFEST.json`。
- `verify.py`：摘要/不变量/干净重建逐字节比对/包内复算器校验。
- `cli.py` / `__main__.py`：命令行入口。

## 对账口径

1. 撤回前可确认 = 候选领取件存在、回执 `applied` 且摘要重算一致、
   `receipt_recorded` 事件 id 严格小于 `release_withdrawn` 事件 id；
   同毫秒一律以持久事件序号（事务提交顺序）裁决。
2. 回执按领取 `seq` 主键去重；重送幂等，不产生第二条记录/事件。
3. 字节与摘要相同不合并领取件：验收 item_id 以 seq/阶段/节点为键。
4. 现场清单是主张；无平台回执的“已装”进入争议补证路由，不计入可确认范围。
5. 签署台账中每个 item 只归属一个 LOT 批次；补签只登记新 item，
   `累计 = Σ 批次 increment`，原份额不得重复计算。

## 产物

见 `handoff_pack/`（构建产物，可随时删除后用 `./run_handoff.sh` 再生）：
`00_交接说明.md`、`README_复走说明.md`、`platform/`、`site/`、
`reconciliation/`、`acceptance/`、`addendum/`、`tooling/`、`MANIFEST.json`。
