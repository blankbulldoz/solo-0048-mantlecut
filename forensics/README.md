# R050/39TA30GK 取证样本 · 复走手册

本目录是「扩大被拒值班记录」的**可复走取证样本**。它用 Mantlecut 自身的真实代码
（HTTP 服务 + SQLite 持久状态）在演示环境重建了下述现场，并提供只读分析器把结论
从事件与端/发布记录里还原出来。

- 诊断记录（结论与证据分级）：[`R050-DIAGNOSTIC.md`](R050-DIAGNOSTIC.md)
- 自动结论单：[`r050-39ta30gk/evidence/conclusions.md`](r050-39ta30gk/evidence/conclusions.md)
- 机器结论：[`r050-39ta30gk/evidence/findings.json`](r050-39ta30gk/evidence/findings.json)
- 构建/分析脚本：[`r050_case.py`](r050_case.py)（仅用 Python 3.11 标准库 + 仓库内 `mantlecut`）

## 案情一句话

同一毫秒（2026-11-18 09:30:00.000 UTC）挤着两条「应用成功」、一次「待确认」（扩大 409）；
事后发布页无阻挡。样本把第三条同毫秒成功（另一轮稳态发布 #1、R2 冻结名单外的晚登记端
`east-late-01`）也放进了事件簇，使简讯的两种读法都成立，复走者需用事件号、领取 seq 与
席位/发布外键把拒绝缺口还原为 **`south-core-01` 对发布 #2 / 版本 #2 的确认缺失**，
并追到应追未追的领取件 **seq #8**（拒绝时仍有效，后过期）与补齐步骤
**09:32 补领 seq #10 + applied 回执（事件 #35）→ 扩大成功（事件 #36）→ 切稳（事件 #41）**。

## 一分钟校验（推荐先跑）

在仓库根目录 `/workspace` 执行：

```sh
python3 -m forensics.r050_case verify
```

该命令会在系统临时目录用全新 SQLite 重建整个案情、运行 8 项取证断言，再对仓库内
已提交的样本目录做一次只读分析。全部通过时退出码为 0，末尾打印
`[verify] 复走校验通过`。不依赖网络、不占用固定端口、不修改仓库内样本。

## 三种复走方式

### 1. 重建并落盘证据包

```sh
python3 -m forensics.r050_case build     # 重建 forensics/r050-39ta30gk/ 并自动分析
python3 -m forensics.r050_case analyze   # 只对现有样本做只读分析，重写 findings/conclusions
```

`build` 会清空并重建样本目录下的 `state.sqlite3*`、`duty/`、`evidence/`；
脚本使用固定时钟与固定操作序列，因此事件号、领取序号、时间戳每次一致
（`findings.json` 里的 `generated_at_utc` 除外）。

### 2. 起真实控制台人工复查

```sh
python3 -m forensics.r050_case serve --port 8796
```

或直接用仓库自带入口（效果相同，使用真实墙钟显示历史时间）：

```sh
python3 -m mantlecut --state forensics/r050-39ta30gk/state.sqlite3 --port 8794
```

浏览器打开（仅监听 127.0.0.1）：

- 发布页（本案核心）：<http://127.0.0.1:8796/lines/r050-expand/releases/2>
  关注席位表：`south-core-01` 行的「应用回执」为 `#10`（补齐件），`west-edge-02=#6`、
  `north-core-02=#7`；页面徽标「已切稳」、等待语「本轮已结束，席位保留供复核」。
- 审计记录：<http://127.0.0.1:8796/lines/r050-expand/events>
  事件按新到旧分页；关键链是事件 #29–#36、#41。
- 端视图：<http://127.0.0.1:8796/lines/r050-expand/subscribers/south-core-01>
  可看到 seq #3（R1 成功）、#8（R2 过期无签收）、#10（R2 已应用）三行领取史。
- 混入端：<http://127.0.0.1:8796/lines/r050-expand/subscribers/east-late-01>
  seq #9 指向发布 #1（同毫秒混入），seq #13 指向发布 #2（切稳后的收敛）。

### 3. 直接查库 / 调 API

```sh
# 只读查询（sqlite3 CLI 可选；Python 标准库也可）
python3 - <<'PY'
import sqlite3
db = sqlite3.connect("file:forensics/r050-39ta30gk/state.sqlite3?mode=ro", uri=True)
for row in db.execute("SELECT id,at_ms,kind,detail FROM events WHERE at_ms=1794994200000 ORDER BY id"):
    print(row)
PY
```

API 与代理调用的完整 SQL/curl 清单见诊断记录第 6 节；六个端的本机演示密钥在
[`r050-39ta30gk/evidence/demo-keys.json`](r050-39ta30gk/evidence/demo-keys.json)
（仅与演示库的 `key_sha256` 对应，勿用于真实环境）。

## 样本目录结构

```
forensics/
├── README.md                     # 本复走手册
├── R050-DIAGNOSTIC.md            # 仓库诊断记录（排查结论 + 证据分级 + 结论上限）
├── __init__.py
├── r050_case.py                  # build / analyze / verify / serve
└── r050-39ta30gk/                # 已构建的 canonical 样本（可直接复查）
    ├── state.sqlite3             # 真实 Mantlecut 状态库（WAL 已 checkpoint）
    ├── duty/
    │   ├── brief.md              # 值班简讯替身（含原始三句表象）
    │   └── scene-fragments.jsonl # F1/F2 应用成功、F3 待确认（同毫秒、无关联键）
    └── evidence/
        ├── transcript.jsonl          # 44 笔 HTTP 交换逐笔记录（含 #34 的 409）
        ├── release-2-at-rejection.json# 拒绝前门槛快照 blockers=[south-core-01]
        ├── demo-keys.json            # 本机演示端密钥
        ├── events.json               # 全部 43 条事件（含解析后的 detail）
        ├── state-export.json         # 全表导出（offers.payload 以 payload_b64 保留）
        ├── findings.json             # 只读分析器的结构化结论 + 8 项校验
        └── conclusions.md            # 自动生成的结论单
```

## 脚本如何保证可复走与可信

1. **走真实产品路径**：`build` 用 `mantlecut.storage.Storage` 建库、
   `mantlecut.server.Server` 在随机回环端口起真实 HTTP 服务，所有操作（建线、登记、
   封存、启动发布、代理 pull/receipt、widen/settle）都经 HTTP JSON 接口完成，
   与 `examples/walkthrough.py` 同一套驱动方式。
2. **时钟是脚本注入的固定毫秒时钟**（`ScriptClock`，同时交给 Storage 与服务），
   因此“同一毫秒簇”和过期边界（seq #8 于 09:31:50 到期、补救发生在 09:32:00）
   是确定性的，而不是靠真实运行的运气。
3. **席位不硬塞**：R2 的冻结名单由产品代码 `cohorts.freeze` 的哈希次序产生，
   脚本用同一公式复算并断言名单恰为 `{south-core-01, west-edge-02, north-core-02}`。
4. **拒绝也留痕在 transcript**：产品本身不把 409 写进 `events`（这是诊断记录
   第 7 节载明的取证缺口），客户端记录器把每次请求/响应（含 409 与响应体）落盘。
5. **分析器只读**：`analyze` 以 `mode=ro` 打开状态库，结合 transcript 与碎片文件
   重建结论，并输出 8 项布尔校验；`verify` 在临时目录从零再演一遍，任何结论漂移都会失败。

## 校验项（findings.checks）

| 校验 | 期望 |
| --- | --- |
| `scene_fragments_are_three_same_ms` | 2 应用成功 + 1 待确认，时间戳同一 |
| `same_ms_cluster_has_three_applied_receipts` | 簇内 3 笔 applied（本轮 2 + 跨轮/端 1） |
| `rejection_409_receipts_pending` | transcript 记录 409，快照 blockers=`[south-core-01]` |
| `missing_is_frozen_trial_seat_for_revision_2` | 缺口端是发布 #2/版本 #2 的 rank1 试发席 |
| `chaseable_offer_existed_at_rejection` | seq #8 拒绝时刻 open 有效、无回执，后转 expired |
| `visible_confirmation_filled_by_reissue_receipt` | seq #10 applied 事件先于 `release_wide` 事件 #36 |
| `cross_round_endpoint_mixin_identified` | 混入回执 E/seq#9 → 发布 #1；E 晚登记且无 R2 席位 |
| `final_release_page_has_no_blocker` | 发布 #2 stable、稳态指针=2、无 open 领取件 |

## 常见问题

- **重新 build 后事件号会变吗？** 不会。全新库 + 固定脚本序列 + 自增主键，ID 与本手册
  引用值一致；只有 `findings.json` 的 `generated_at_utc` 是运行时刻。
- **可以把 `state.sqlite3` 拷到别处用 `python3 -m mantlecut --state ...` 打开吗？**
  可以；构建结束已做 `wal_checkpoint(TRUNCATE)`，目录中无 `-wal/-shm` 侧车。
  用自带入口启动时会用真实时钟，只影响新写入，不改变历史 `at_ms` 展示。
- **想改案情（换缺失端/加第二轮）怎么办？** 调整 `r050_case.py` 顶部常量与
  `script_incident` 的编排即可；分析器以 `SLUG/T_INC` 与库内外键为准，
  改后先跑 `verify`。注意席位由哈希决定，换节点名后用 `compute_trial_roster()`
  或构建输出确认角色。
- **为什么没有修改 `mantlecut/` 产品代码？** 本任务交付的是取证样本与诊断记录；
  诊断记录第 7 节已把“拒绝不落审计事件”列为系统级取证缺口并给出改进建议，
  未在本次样本中改动基线行为（基线 15 个走查场景全部保持通过）。
