# 取证说明 · r051 旧端回单诊断样本

> 本目录是为一起真实形态的排障留的**可运行诊断样本 + 取证规程**。
> 案情简讯见 [`brief.md`](brief.md) / [`brief.json`](brief.json)；
> 所有结论都由仓库里的真实 `mantlecut` 模块（`rules` / `wire` /
> `revisions` / `rollout` / `offers` / `receipts` / `events`）在真实
> SQLite 状态上复算，不是写死的答案。

## 0. 一句话结论

- 旧代理回单上只剩包摘要 `325fcd70…b5e6f`，而样本中**同一旧端
  `old-relay-07` 的两轮发布 R1、R2 恰好合成出逐字节相同的制品**
  （已用 `cmp` 与 SHA-256 双证）。因此**仅凭摘要不可能把包认到具体一轮**；
  认轮的充分证据是摘要之外的 `seq → offers.release/revision → receipts →
  events` 绑定链。
- 值班记录“预览里看到了新值”对应的候选稿（revision #3）带一个
  **只命中 `old-relay-07` 的叠层组合**，合成出 `compression=gzip`，
  被代际 1 编码以 `legacy_compression` 拒绝、封存被
  `compatibility_blocked` 拦截。因此只能确定性地证明该候选
  **“不能对该端生成/下发”**——它永远不可能产出回单里的摘要。
- 交接：**认轮问题第一棒交取件调查**（找回 seq）；**预览新值问题交改稿人**
  （修叠层或升级端协议）。两条线证据独立、互不阻塞，诊断器会分别出交接单。

## 1. 运行方式

需要 Python 3.11+（标准库 sqlite3 即可），在仓库根目录执行：

```sh
# 一键：临时库重建案情 → 导出证据 → 三轮诊断 → 10 项自证检查（不联网、不污染仓库）
python3 -m forensics.cli run

# 用同一份简讯，对已提交的证据包做降级诊断（接班人的标准动作）
python3 -m forensics.cli diagnose

# 若从代理本机日志/原始回单找回领取序号，带 seq 做完整认轮校验
python3 -m forensics.cli diagnose --recovered-seq 4

# 在 .forensics/r051/state.sqlite3 重建可手工复查的状态库，
# 并刷新 forensics/case/ 下的证据包、字节与报告
python3 -m forensics.cli build

# 也可以直接指向重建出的状态库诊断
python3 -m forensics.cli diagnose --state .forensics/r051/state.sqlite3 --recovered-seq 4
```

也支持 `python3 /workspace/forensics/cli.py run` 这种脚本直跑方式
（CLI 会自行把仓库根加入 `sys.path`）。

预期 `run` 末尾输出 `10/10 项通过` 与
`✓ r051 诊断样本端到端自证全部通过`，退出码 0。

## 2. 仓库里的样本文件

| 路径 | 作用 |
|---|---|
| `brief.md` / `brief.json` | **同样的简讯**：只剩摘要的回单信息 + 值班记录 + 待决问题；刻意不含 seq/轮次 |
| `case.py` | 固定案情常量：配置线、三个端、两轮版本、独占候选与修复候选、固定时钟 |
| `builder.py` | 用真实服务模块在 SQLite 上复演整条工作流（登记→封存→试发→领取→回执→扩大→切稳→拒封候选），导出证据包 |
| `engine.py` | 诊断引擎：字节目录复算、摘要认轮、seq 链十项校验、候选全端生成性与独占组合证明、路由规则、自证检查 |
| `cli.py` / `__main__.py` | 命令行入口 `build` / `diagnose` / `run` |
| `case/evidence-bundle.json` | 取证包：通道、端、封存版本（含 base/layers）、发布、席位、领取件（含 payload Base64）、回执、持久事件、候选评估、样本答案 |
| `case/diagnosis-report.json` | 综合诊断报告：降级诊断 + 各 seq 完整链演示 + 10 项检查 |
| `case/checks.json` / `build-info.json` | 自证结果与构建元数据 |
| `case/artifacts/old-relay-07-round1.bin`、`-round2.bin` | 两轮发布对旧端的**原始 UTF-8 制品**（`cmp` 相同） |
| `case/artifacts/old-relay-07-round1.pretty.json` | 该字节解码后的规范 JSON |
| `case/artifacts/candidate-candidate-blocked-old-relay-07.json` | 独占候选在每个端上的合成/编码判定 |
| `case/artifacts/candidate-candidate-repaired-old-relay-07.json` | 修复候选的判定 |

运行 `build` 生成的 SQLite 状态库在 `.forensics/`（已 gitignore），
可用 `sqlite3 .forensics/r051/state.sqlite3` 直接查表复查；
`forensics/case/` 是可提交、可离线审阅的取证快照。

## 3. 案情时间线（固定时钟，重建恒定）

配置线 `r051-legacy-receipt`「旧端回单·两轮同字节取证样本」，三个订阅端：

| 端 | 协议 | 标签 | 角色 |
|---|---|---|---|
| `old-relay-07` | **1（整数秒、仅 off 压缩）** | `site=ridge, fleet=legacy, cabinet=old-relay` | 涉事旧代理 |
| `old-relay-11` | 1 | `site=ridge, fleet=legacy, cabinet=rack-b` | 另一旧端（对照） |
| `new-relay-09` | 2（保留毫秒与压缩） | `site=ridge, fleet=modern, cabinet=new-relay` | 现代端（对照） |

| 事件号 | 操作 | 关键绑定 |
|---|---|---|
| 2–4 | 登记三端 | 协议与标签自登记起固定 |
| 5–6 | 草稿 v1《第一轮 · 全线采样 95》封存 | signature `75fcad7f…276c`，预检 checked=3 |
| 7 | **R1** 启动，fraction=100，冻结 3 席 | release #1 → revision #1 |
| 8–9 | `old-relay-07` 领取 **seq=1** 并 applied | offer/回执摘要均为 H |
| 10–13 | 另两端 seq=2、3 签收 | seq=2（old-relay-11）字节也是 H（见 §4 注） |
| 14–15 | R1 扩大、切稳 | `channels.stable_release=1` |
| 16–17 | 草稿 v2《第二轮 · 现代端采样新值 88》封存 | signature `6f9ce9bc…f1919` |
| 18 | **R2** 启动（100% 试发，仍在 trial） | release #2 → revision #2 |
| 19–20 | `old-relay-07` 再次领取 **seq=4** 并 applied | offer/回执摘要仍为 H |
| 21 | 候选 C（revision #3）建稿，**未封存** | 封存在预检处被拒（无事件、无制品） |
| 22–23 | 修复候选 C′（revision #4）建稿并封存 | signature `a6ab91ae…0cdd4` |

简讯中的 H：

```text
325fcd701045ff6b0adfad6151287b0af6c680242ffb280611e4e8352ddb5e6f
```

## 4. 现象一：同一旧端两轮发布产出相同字节

- v1 的叠层只有 `ridge-sample`（priority 10，`when={site: ridge}`，
  patch `sampling=95`），对 `old-relay-07` 生效。
- v2 保留同一层，只**新增** `modern-sample-new`（priority 30，
  `when={fleet: modern}`，patch `sampling=88`）。旧端标签没有
  `fleet=modern`，该层不命中；按“优先序从低到高、最后赋值覆盖”的规则，
  旧端的有效配置与 v1 完全一致。
- 代际 1 编码把毫秒换算成整数秒、剔除 `poll_ms/flush_ms/compression`
  并改写为 `poll_s/flush_s`，再经 `canonical()`
  （`sort_keys`、紧凑分隔、`ensure_ascii=False`）确定性序列化。
  两轮对旧端的制品都是这 92 字节：

  ```json
  {"burst":24,"flush_s":8,"inflight":64,"poll_s":2,"sampling":95,"upstream":"collector-ridge"}
  ```

  即 `case/artifacts/old-relay-07-round1.bin` 与 `-round2.bin`，
  `cmp` 无差异，SHA-256 同为 H。

**取证含义**：这不是 SHA-256 碰撞，而是**两轮不同封存内容在该端的合成结果
语义相同**（差异叠层不命中该端）。回执摘要绑定的是“字节内容”，
不是“发布轮次”。所以在回单只剩 H 时，R1 与 R2 对调查者不可区分；
证据包中 H 还同时出现在 `old-relay-11` 的 seq=2 上——这也说明
端身份是绑定的一部分，脱离 `(node, seq)` 谈 H 会串端。

## 5. 现象二：只在该端命中的叠层组合下，候选无法下发

值班看到的“新值”对应候选 C（revision #3），叠层组合为：

```json
[
  {"id": "combo-ridge-window", "priority": 10,
   "when": {"site": "ridge"}, "patch": {"flush_ms": 12000}},
  {"id": "legacy-cabinet-compress", "priority": 20,
   "when": {"fleet": "legacy", "cabinet": "old-relay"},
   "patch": {"compression": "gzip"}}
]
```

- 全样本逐端复算命中清单：
  - `old-relay-07`：`["combo-ridge-window", "legacy-cabinet-compress"]`
    —— **这个完整组合只命中它一个端**（`engine` 的
    `exclusive_combo.unique_to_target=true`）；
  - `old-relay-11`：只命中 `combo-ridge-window`（`cabinet=rack-b` 不匹配）；
  - `new-relay-09`：只命中 `combo-ridge-window`（`fleet=modern` 不匹配）。
- 对 `old-relay-07` 合成出的规范有效值含
  `"compression": "gzip"` 与 `"flush_ms": 12000`；`wire.encode(..., protocol=1)`
  在序列化前直接抛出：

  ```text
  Rejected(legacy_compression, "代际 1 无法表达配置指定的压缩方式")
  ```

  （若把窗口改成非整秒倍数，则会得到 `legacy_precision`；两条代际边界
  在 `mantlecut/wire.py` 中都有实现。）
- 链路后果（全部由真实代码产生）：
  1. 规则预览 `revisions.preview` 仍返回 `effective` 与 `matched`，
     但 `compatible=false, error=legacy_compression`
     —— 值班员正是在预览里“看到了新值”（规范值），而协议结果不可编码；
  2. `revisions.preflight` 的 failures 恰有一条 `node=old-relay-07`；
  3. `revisions.seal` 抛 409 `compatibility_blocked`：
     `old-relay-07无法封存：代际 1 无法表达配置指定的压缩方式`；
  4. 封存不成则不能 `rollout.start`，系统中**不存在**该候选的
     release / offer / payload / 摘要。它在逻辑上不可能成为旧代理回单里的 H。
- 阳性对照与修复：同一规范有效值按代际 2 编码成功（含 `compression":"gzip"`），
  证明问题是旧端协议表达边界而非配置非法；修复候选 C′（revision #4）
  追加 priority=90、同选择器的 `legacy-cabinet-safe` 层把压缩显式置回
  `"off"`（也可用 `null` 删除），旧端编码通过并成功封存，
  其旧端制品摘要为 `242bec15…3e609`（窗口 12s 的整数秒形态）。

## 6. 诊断判定矩阵（接班人的核心规程）

诊断器把证据分成三个层级，结论强度严格对应证据齐全程度：

### E0 · 只有简讯（node + H + 值班记录）

没有配置目录时，H 只是一串十六进制。不能认轮，也不能判断候选。

### E1 · 简讯 + 平台配置目录（封存版 base/layers、端标签与协议）

用与服务完全相同的 `rules.resolve → contract.enforce → wire.encode →
canonical` 逐轮逐端重算，建立 H 的映射：

| E1 复算结果 | 能得出的结论 | 不能得出的结论 |
|---|---|---|
| H 命中 **≥2 轮同字节**（**本案**：R1/R2） | H 对应共享字节内容 X；轮次候选集 {R1,R2} | **不能把包认到具体一轮**；不能判断值班新值是否在包内 |
| H 唯一命中一轮且无同字节他轮 | 字节内容强指向该封存版/该轮（确定性合成 + 标签固定） | 严格的“这张回单属于哪次领取”仍需 seq 绑定 |
| H 零命中 | 任何已发布轮次都不产出该字节 | 需排查未封存草稿、其他实例/环境、摘要转录 |

同一层还可以对预览候选做**生成性判定**（不依赖任何回执）：

- 编译成功 → 只能证明**候选能生成字节**；是否已封存/发布要另查；
- 编译失败带错误码（**本案 C**）→ 可以确定性证明**候选不能生成、不能下发**，
  这是对“预览新值”这条线的终局性否定。

### E2 · E1 + 找回的 seq 绑定链

证据包括：代理本机应用日志/原始领取响应/导出前回单中的 `seq`，以及平台
SQLite 中 `offers(seq,node,release,revision,sha256,payload)`、
`receipts(seq,sha256,result)`、`events(id,kind,detail)`。
`diagnose --recovered-seq N` 会执行十项校验（见引擎 `_verify_chain`）：

1. `(node, seq)` 的 offer 存在（端身份 + 序号）；
2. `offer.sha256 == 简讯 H`；
3. receipt 存在且 `receipt.sha256 == offer.sha256 == H`；
4. 回执终态为 applied；
5. `offer.release` 指向真实 release；
6. release 指向**已封存** revision；
7. 按该 revision 与端标签重算字节摘要 == H；
8. 审计流有 `offer_issued(seq, release)` 且事件号可追踪；
9. 审计流有 `receipt_recorded(seq, release)`；
10. 全部通过 → 输出 `specific_round` 与 `(release_id, revision_id, seq, event_ids)`。

本案实测：

- `--recovered-seq 1` → 十项全 PASS，**认到 R1 / v1**，审计事件 8、9；
- `--recovered-seq 4` → 十项全 PASS，**认到 R2 / v2**（样本设定的失缩影单来源），
  审计事件 19、20；
- 若拿 `old-relay-11` 的 seq=2 来认 `old-relay-07`，第一项即 FAIL
  （端身份不匹配），证明绑定必须三元组齐全。

**所以“证据齐全”的标准表述是**：摘要 H 提供内容指纹；要认到具体一轮，
必须再有一个把**本次回单**与**某个领取 seq** 绑定起来的凭据（代理侧记录或
未被降级的回单），并用平台持久链完成 `seq→release→revision→重算字节→审计`
的闭环。字节相同的两轮恰恰说明：**在同字节情形下，seq 是唯一的轮次判别键**。

### E3 · E2 + 链路来源旁证

代理应用日志、回单导出管道日志、状态库一致性备份等，用于解释 seq 为何遗失、
确认代理实际应用的字节与回报一致，并完成交接归档。

## 7. 据此把核查交给正确的人

诊断器在报告 `routing.handoffs` 中产出两张交接单；规程如下：

| 诊断情形 | 轮次归属结论 | 候选生成性结论 | 后续核查负责人 |
|---|---|---|---|
| **本案初始态**（E0+E1，seq 未找回） | 歧义 {R1,R2} | C 不能生成（`legacy_compression`，独占组合） | **取件调查第一棒**：找回 seq；**改稿人并行**：修 C |
| 补齐 seq=4 且链校验全过 | 认到 R2/v2 | 同上 | 取件线闭环归档；改稿线独立修稿 |
| 补齐 seq=1 且链校验全过 | 认到 R1/v1 | 同上 | 同上（说明同一 H 可被任一 seq 认轮，取决于真实回单） |
| H 唯一命中一轮、seq 缺失 | 字节强指向该轮 | 视候选 | 取件补 seq 复核后闭环 |
| H 零命中 + 候选编译失败 | H 不属于任何发布包 | 候选不能生成 | **改稿人**修候选；**取件/运维**查 H 的来源环境与导出转录 |
| 候选编译成功且其哈希恰为 H，但无发布记录 | — | 候选**能**生成却未走发布 | **取件/运维**查是否绕过封存、跨实例或手工制品 |
| 候选编译成功且已封存发布 | 正常版本 | 能生成 | 改稿人走试发/扩大标准流程 |

### 交给取件调查（代理侧 / 平台数据）的材料

- `forensics/brief.json` 与 `forensics/case/evidence-bundle.json`
  （或样本状态库 `.forensics/r051/state.sqlite3`）；
- H 与两个候选 seq 映射：`seq=1→R1/v1`、`seq=4→R2/v2`（均属
  `old-relay-07`，回执 applied、三方摘要一致）；
- 明确要找的东西：代理本机拉取/应用日志中该回单的 `seq`、
  `pull` 响应存档（含 `seq/release/revision/sha256/expires_ms`）、
  回单导出/迁移任务对 seq 字段的处理；
- 工具复核命令：`python3 -m forensics.cli diagnose --state <state.sqlite3> --recovered-seq <seq>`；
- 真实环境对应排查：按 `PROJECT_SPEC.md` 的服务边界，发布、汇总读与代理交换
  共用同一 SQLite 路径；可用 SQLite 一致性备份迁移状态后查
  `offers / receipts / events`，代理 HTTP 侧用每端领取密钥调用
  `/agents/<slug>/<node>/pull` 与 `/receipts`。

### 交给改稿人（配置线作者）的材料

- 候选 revision #3《候选·旧柜叠层压缩（预览新值）》的 base/layers
  （见证据包 `candidates[0]`）与预览判定：
  `compatible=false / legacy_compression`，独占组合命中端仅 `old-relay-07`；
- 约束依据：代际 1 只接受整数秒间隔/窗口且 `compression` 必须为 off
  （`mantlecut/wire.py`）；封存检查对每个注册端做可表达性预检
  （`mantlecut/revisions.py:preflight`）；
- 修复范例 revision #4：追加更高优先序层
  `{"id":"legacy-cabinet-safe","priority":90,"when":{"fleet":"legacy","cabinet":"old-relay"},"patch":{"compression":"off"}}`
  （或 `patch: {"compression": null}` 删除后走关闭语义），
  预览 `compatible=true` 后再封存；另一路径是为该端升级协议代际到 2
  （登记信息自登记起固定，需按端身份变更处理并核对现行版本兼容）；
- 请改稿人在值班记录上补注：预览展示的是**规范合成值 + 协议结果**，
  `compatible=false` 时“看到新值”只代表草稿合成出了该值，不代表能下发。

## 8. 本轮诊断的实测输出（摘要）

`python3 -m forensics.cli diagnose` 的关键判定（完整文本见
`case/diagnosis-report.json`）：

```text
【轴一】判定：ambiguous_round
  H 同时等于 2 轮发布对 old-relay-07 的合成字节（release [1, 2]）
  · 命中 R1 / 封存版 v1《第一轮 · 全线采样 95》 stage=stable
  · 命中 R2 / 封存版 v2《第二轮 · 现代端采样新值 88》 stage=trial
  平台留存同摘要回执绑定：seq=1 → R1/v1；seq=4 → R2/v2（均三方复算一致）

【轴二】未提供找回的 seq → 本轮只做摘要层与候选层诊断

【轴三】
  · candidate-blocked：无法生成 ✗ legacy_compression
    命中叠层 ['combo-ridge-window','legacy-cabinet-compress']；同组合端=['old-relay-07']；独占=True
    封存：被拒 compatibility_blocked
  · candidate-repaired：可生成 ✓ sha=242bec15…3e609；封存通过

【交接路由】
  总建议：先交 取件调查 找回 seq 绑定；预览新值线交 改稿人 修稿，两线互不阻塞。
```

`run` 的十项自证覆盖：同字节现象（A1）、两轮身份不同且 seq 不同（A2）、
候选不可生成错误码（B1）、组合独占（B2）、封存门禁拦截（B3）、
修复候选可生成可封存（B4）、同值代际 2 可表达（B5）、
降级判定歧义（D1）、seq 分别认到 R1/R2（D2）、双 owner 路由齐全（R1）。

## 9. 取证规程要点（对真实事故同样适用）

1. **先固定证据源**：保留服务所用 SQLite 状态库的一致性副本
   （服务关闭后可用 SQLite 备份手段）、代理本机日志、回单导出文件；
   不要在原库上直接试验性写入。
2. **区分三种摘要**：字节摘要（`sha256(body)`，绑定内容）、
   回执记录（`seq + sha256 + node`，绑定领取）、
   版本签名（封存 base+layers 的 canonical 摘要，绑定草稿）。
   本案遗失的是第二种里的 seq，只剩第一种。
3. **复算必须走同一管线**：标签匹配、优先序、最后覆盖、`null` 删除、
   关闭压缩语义、代际换算与 canonical 序列化都以仓库代码为准；
   不要手算 JSON 或用浏览器预览的展示文本当字节。
4. **认轮要闭环**：任何“我觉得是第几轮”的结论都必须能通过
   seq 链十项校验；同字节轮次尤其如此。
5. **生成性是独立问题**：候选能不能生成，只取决于
   `base+layers+端标签+协议代际`，与代理是否取件无关；
   预览不兼容/封存被拒的候选不应进入取件排查范围。
6. **交接要带可复算材料**：给接手人的不是判断，而是简讯、证据包/库路径、
   复算命令与待补证据清单（本目录即按此组织）。

## 10. 边界与说明

- 本样本是**教学/演练夹具**：案情为固定常量构造，但每一步都经过
  `mantlecut` 真实模块与 SQLite 持久化/状态机，诊断引擎复算的是同一套代码。
- 现象一是“不同轮次对同一端的合成字节相同”的**语义重复**（已证明字节
  逐值相等），与哈希函数碰撞无关。
- 诊断器在受信单机、同一状态库、代码版本一致的前提下成立；
  跨实例/跨版本取证时需先核对 `mantlecut` 版本与状态库 `user_version`。
- 本目录不启动 HTTP 服务、不监听端口、不访问网络；`run` 全部在
  `tempfile` 临时目录完成。
