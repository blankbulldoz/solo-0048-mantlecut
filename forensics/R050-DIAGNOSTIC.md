# 仓库诊断记录 · R050/39TA30GK「扩大被拒」值班记录排查

- 案号：R050/39TA30GK（对应任务分支 `task/r050-run-39ta30gk`）
- 配置线：`r050-expand`（标题「值班 R050 取证线」），演示库 `forensics/r050-39ta30gk/state.sqlite3`
- 场景时钟：2026-11-18 07:30–09:34 UTC（脚本编排的固定毫秒时钟；样本实际构建于 2026-12-02）
- 样本入口：`python3 -m forensics.r050_case verify`（临时目录确定性重建 + 8 项断言）
- 自动结论单：[`r050-39ta30gk/evidence/conclusions.md`](r050-39ta30gk/evidence/conclusions.md)；机器结论：[`findings.json`](r050-39ta30gk/evidence/findings.json)
- 复走手册：[`forensics/README.md`](README.md)

> 本记录是在 Mantlecut（层签）演示环境中固化的**可复走取证样本**的诊断结论。
> 所有业务记录均由仓库真实代码（`mantlecut` 包）经真实 HTTP 服务写入同一个 SQLite 状态库；
> 取证脚本只编排操作序列与毫秒时钟，并逐笔记录 HTTP 交换，**没有直接改写任何业务表**。
> 因此本记录回答的是：“任务描述的那种值班简讯表象，在本系统里如何被精确还原、哪些结论能下到哪一级。”

---

## 1. 委托表象

值班记录（简讯）称：一次扩大发布被拒；现场只留下两条「应用成功」和一次「待确认」，
三条记录挤在同一毫秒；过后再看发布页，阻挡已经消失。简讯本身不带端名、发布号、版本号、
领取序号或事件号，因此存在两种都与字面相容的读法：

- **读法 α（本轮）**：两条成功是本轮冻结试发席对新版本的回执，「待确认」是本轮扩大门槛拦截；
- **读法 β（混入）**：两条成功里混进了另一轮发布（上一个稳态）或另一个端（本轮冻结名单之外）
  在同一毫秒的确认，简讯把不同 scope 的记录并列在了一起。

本次排查的目标是让复走者仅凭 `events` 与端/发布记录就能判定：

1. 拒绝那次缺的是**哪台端对哪个版本**的确认；
2. 当时**有没有应追的领取件**；
3. 发布页现在看到的确认是**哪一步**才补齐的；
4. 证据不足处，明确写出结论上限。

---

## 2. 现场保留物与证据地图

| 证据 | 路径 | 作用 |
| --- | --- | --- |
| 简讯替身 | `r050-39ta30gk/duty/brief.md` | 值班简讯原文（合成预置现场） |
| 三枚碎片 | `r050-39ta30gk/duty/scene-fragments.jsonl` | F1/F2「应用成功」、F3「待确认」，时间戳均为 `1794994200000`（09:30:00.000 UTC），关联键刻意留空 |
| 持久状态库 | `r050-39ta30gk/state.sqlite3` | 权威业务记录：43 条事件、2 个发布、10 行席位、6 个订阅端、13 件领取、12 笔回执（seq #8 无回执） |
| HTTP 逐笔记录 | `r050-39ta30gk/evidence/transcript.jsonl` | 44 笔请求/响应；含交换 #33 门槛快照与 #34 的 409 拒绝 |
| 拒绝前门槛快照 | `r050-39ta30gk/evidence/release-2-at-rejection.json` | 09:30:00 拒绝前 `GET /releases/2` 的完整 JSON |
| 全库导出 | `r050-39ta30gk/evidence/state-export.json`、`events.json` | 不打开 SQLite 也能核对全部行 |
| 演示密钥 | `r050-39ta30gk/evidence/demo-keys.json` | 六个端的本机演示 Bearer 密钥（与库内 `key_sha256` 对应） |
| 分析结论 | `r050-39ta30gk/evidence/findings.json`、`conclusions.md` | 只读分析器产出的结构化结论与校验结果 |

复走者可以三条路径互相印证：

```sh
# 路径 A：一键在临时目录重建并断言（不碰仓库内样本）
python3 -m forensics.r050_case verify

# 路径 B：重建仓库内样本并重算结论
python3 -m forensics.r050_case build
python3 -m forensics.r050_case analyze

# 路径 C：用样本库启动真实控制台，按页面点击复查
python3 -m forensics.r050_case serve --port 8796
#   http://127.0.0.1:8796/lines/r050-expand/releases/2   发布页
#   http://127.0.0.1:8796/lines/r050-expand/events      审计记录
#   http://127.0.0.1:8796/lines/r050-expand/subscribers/south-core-01
```

---

## 3. 案情时间线（全部 ID 可在证据文件中复核）

### 3.1 前序轮次：发布 #1 走完试发→扩大→切稳（07:30–07:38）

- 事件 #1 `channel_created`：建线 `r050-expand`。
- 事件 #2–#6：登记原五端（含两个代际 1 端 `west-edge-01`、`north-edge-01`）。
- 事件 #7/#8：版本 #1《稳态 · 主采集窗口》草稿与封存，摘要 `53b20eef…ff39c5`，封存预检 `checked=5`。
- 事件 #9：**发布 #1**（revision 1，fraction=100）启动，`total=5 trial=5`，五席全冻结。
- 事件 #10–#19 / 领取 seq #1–#5：五端各自 pull + applied 回执（07:32:10–07:32:18）。
- 事件 #20 `release_wide`（07:37，detail `confirmed=5 required=5`）、事件 #21 `release_stable`（07:38，5/5）：
  发布 #1 成为 `channels.stable_release=1`。

> 注意：`releases` 表中历史轮次的终态也保留为 `stage='stable'`（发布 #1、#2 各一行）；
> “当前稳态”以 `channels.stable_release` 指针为准，本样本最终指向 #2。

### 3.2 本轮：版本 #2 与发布 #2 的冻结名单（09:00–09:29:50）

- 事件 #22/#23：版本 #2《R050 取证版 · 南窗延长》封存，摘要
  `de07051912181b06b82b03a8e82f8824805cb432bf112e0f0cfad9977d7f86ed`。
  叠层在 V1 的 `west-colder`（sampling=70）上增加 `south-long-window`（south 端 flush_ms=12000，
  仍是 poll_ms=2000 的整数倍）与 `north-batch`（north 端 burst=32 ≤ inflight=64）；无 compression，
  代际 1 两端亦可表达，封存通过。
- 事件 #24（09:05:00）：**发布 #2**（revision 2，fraction=60）启动。席位由
  `cohorts.freeze` 按 `sha256("r050-expand/2/<node>")`  hex 次序确定性排名、向上取整
  `ceil(5×60/100)=3`，冻结名单为：

  | rank | 端 | 协议 | 标签 | trial | 角色 |
  | --- | --- | --- | --- | --- | --- |
  | 1 | **`south-core-01`** | v2 | site=south, tier=core | 是 | **M：被拒时唯一缺口** |
  | 2 | `west-edge-02` | v2 | site=west, tier=edge | 是 | A：同毫秒成功之一 |
  | 3 | `north-core-02` | v2 | site=north, tier=core | 是 | B：同毫秒成功之一 |
  | 4 | `west-edge-01` | v1 | site=west, tier=edge | 否 | C：扩大后补确认 |
  | 5 | `north-edge-01` | v1 | site=north, tier=edge | 否 | D：切稳前补确认 |

  构建脚本用同一哈希公式复算并断言该名单（`compute_trial_roster`），复走者可独立重算。
- 事件 #25（09:20:00）：第六端 **`east-late-01`**（site=east, wire=2）登记——**晚于发布 #2 启动 15 分钟**，
  按规格不插入冻结席位；其适用目标按 `targets.for_node` 落到当前稳态发布 #1。
- 事件 #26/#27（09:29:30）：A、B 领取发布 #2 制品，领取 seq **#6、#7**（TTL 120s，09:31:30 到期）。
- 事件 #28（09:29:50）：M `south-core-01` 领取发布 #2 制品，领取 seq **#8**，
  摘要 `a685cd299c2b8ab34f8848b0605123b92fe4fc911c528b76e58a944933668f5b`，
  `expires_ms=1794994310000`（**09:31:50 UTC 到期**）。此后 M 没有提交任何回执。

### 3.3 同一毫秒簇 T_INC = 09:30:00.000（事件 #29–#32；交换 #29–#34）

| 事件号 | HTTP 交换 | 事实（`events.detail` / transcript） | 归属 |
| --- | --- | --- | --- |
| #29 | #29 `POST …/west-edge-02/receipts` 200 | `receipt_recorded` node=west-edge-02 seq=**6** release=**2** result=applied | 本轮 R2 / A |
| #30 | #30 `POST …/north-core-02/receipts` 200 | `receipt_recorded` node=north-core-02 seq=**7** release=**2** result=applied | 本轮 R2 / B |
| #31 | #31 `POST …/east-late-01/pull` 200 | `offer_issued` node=east-late-01 seq=**9** release=**1** revision=1 | **另一轮/另一个端（混入项）** |
| #32 | #32 `POST …/east-late-01/receipts` 200 | `receipt_recorded` node=east-late-01 seq=**9** release=**1** result=applied，摘要 `69176fd3…0f3d6` | 混入项落账 |
| —（只读） | #33 `GET /api/channels/r050-expand/releases/2` 200 | 快照：stage=trial，required=3 confirmed=2，`blockers=["south-core-01"]`；M 行 `latest="open"`、`applied_seq=null`；A=`applied_seq 6`、B=`7` | 拒绝前门槛 |
| **无事件行** | **#34 `POST …/releases/2/widen` → 409** | `{"error":"receipts_pending","message":"待确认订阅端：south-core-01"}` | **扩大被拒** |

这就是简讯里“两条应用成功 + 一次待确认”的物理来源：简讯的 F1/F2 对应簇内成功文案，
F3 对应 #34 的门槛拦截；但库内同一毫秒实际有 **3 笔** applied 回执（#29、#30、#32），
简讯只带走了其中两条的口述，且没有任何关联键。

**关键取证事实：那次 409 没有写入 `events` 表。** `mantlecut/rollout.py:61-63` 在门槛有
blockers 时直接 `raise conflict("receipts_pending", …)`，而成功才在 `rollout.py:76`
`events.record(... f"release_{target}" …)`；拒绝路径上没有任何持久化。服务端也不把访问日志
落到仓库。因此“被拒”在产品状态库里的直接痕迹只有门槛状态本身（随后会被补齐覆盖），
本样本中它靠复走客户端的 transcript #34 与拒绝前快照 #33 固定下来。这一点决定了第 7 节的结论上限。

### 3.4 补齐与放行（09:32–09:34）

- 09:32:00（T_FIX）交换 #35：M 再次 pull。服务端发现其唯一 open 件 seq #8 已过
  `expires_ms`（09:31:50 < 09:32:00），先把 #8 置 `expired` 并记**事件 #33 `offer_expired`
  seq=8**，随即为同一目标合成确定字节、签发新件 seq **#10**（**事件 #34 `offer_issued`**；
  因 V2 对 M 的合成字节不变，#10 的 SHA-256 与 #8 相同 `a685cd29…668f5b`——但领取序号不同，
  回执绑定的是 `(seq, sha256)`，旧 seq 不会因此复活）。
- 09:32:00 交换 #36：M 对新件 #10 提交 applied 回执 → **事件 #35 `receipt_recorded` seq=10**，
  `receipts.received_ms=1794994320000`；#10 状态 `applied`。
- 09:32:05（T_W）交换 #37：重试 `widen` → **200**，**事件 #36 `release_wide`
  confirmed=3 required=3**（试发门槛口径）；返回体已是 wide 阶段的全量口径
  `blockers=["west-edge-01","north-edge-01"]`（required=5）——门槛分母在扩大瞬间从
  “3 个冻结试发席”切换为“本轮冻结的全部 5 席”。
- 09:33:05/09:33:06：C `west-edge-01` 领 seq #11 并回执（事件 #37/#38）；
  D `north-edge-01` 领 seq #12 并回执（事件 #39/#40）。两位均为代际 1，V2 的整数秒编码正常。
- 09:33:10（T_STABLE）交换 #42：`settle` → 200，**事件 #41 `release_stable`
  confirmed=5 required=5**，`channels.stable_release=2`，发布 #2 `stage=stable`、
  `ended_ms=1794994390000`。发布页至此显示「本轮已结束，席位保留供复核」、无阻挡。
- 09:34:10：晚登记端 E 对新稳态 #2 领取 seq #13 并 applied（事件 #42/#43），完成收敛；
  E 始终不是发布 #2 的席位。

---

## 4. 三个必答问题的还原结论

### 4.1 拒绝那次缺的是哪台端对哪个版本的确认

**`south-core-01` 对发布 #2 所封版本 #2《R050 取证版 · 南窗延长》（revision id=2，
摘要 `de070519…7f86ed`）的应用回执。**

证据闭环：

1. 拒绝前快照 `evidence/release-2-at-rejection.json`：`stage=trial, required=3, confirmed=2,
   blockers=["south-core-01"]`，M 行 `latest="open", applied_seq=null`；A/B 行
   `applied_seq=6/7`。
2. transcript #34 的 409 响应原文：`待确认订阅端：south-core-01`，错误码 `receipts_pending`
   （`mantlecut/rollout.py:62-63` 的门槛文案就是 blockers 列表）。
3. 席位表：M 是发布 #2 的 rank 1 且 `trial=1`，属于 `rollout.status` 在 trial 阶段的
   required 集合（`release["widened_ms"] is None or seat["trial"]`，见 `rollout.py:20`）。
4. 回执绑定：M 针对发布 #2 的领取件 #8 无 `receipts` 行；其唯一 R2 applied 件是 09:32 才出现的 #10。
   而 A/B 的 seq #6/#7 回执 `received_ms` 正是簇时刻，且 `offers.release=2`，
   满足“旧目标回执不能替代当前目标”的绑定要求。

### 4.2 有没有应追的领取件

**有，且拒绝时刻它仍是一件有效（open、未过期）的领取件：seq #8。**

- `offers` 行：seq=8，`slug=r050-expand, node=south-core-01, release=2`，
  `sha256=a685cd29…668f5b`，`issued_ms=1794994190000`（09:29:50），
  `expires_ms=1794994310000`（09:31:50），最终 `state=expired`。
- 拒绝时刻 T_INC=09:30:00 满足 `issued_ms ≤ T_INC < expires_ms`，且 `receipts` 中没有 seq=8：
  即件已按协议发给该端、摘要可核验，但端没有回 `applied/rejected`——这就是值班应当追的领取件。
- 它在拒绝后 1 分 50 秒到期：09:32:00 M 重新 pull 时被 `offers.pull` 的过期清理关闭
  （事件 #33 `offer_expired seq=8`）。按 `receipts.accept` 的规则，过期件的首次回执会被
  `offer_expired` 409 拒绝（`receipts.py:30-31`），所以**追旧件本身已无意义，正确动作是让端重新 pull
  取得新 seq**——样本中正是这样补齐的。
- 终态全库 `state='open'` 的领取件为 **0**；M 端视图（`GET /api/channels/.../subscribers/south-core-01`）
  的三件历史清晰可见：seq #3（R1/V1，07:32 applied）、seq #8（R2/V2，expired 无签收）、
  seq #10（R2/V2，applied @09:32）。

### 4.3 现在看到的确认是哪一步补齐的

**是 09:32:00 的「过期清理 + 补领新件 seq #10 + 对新件提交 applied 回执」这一步补齐的，
不是 09:30 同毫秒簇里的任何一条记录。**

- 发布页/API 现在显示 M 的 `applied_seq=10`（`cohorts.status` 的子查询取该端该发布
  `state='applied'` 的最大 seq），对应回执事件 **#35**、`received_ms=1794994320000`。
- 补齐后 5 秒（09:32:05）重试扩大成功（事件 #36，transcript #37 为 200）；
  09:33:10 全员（含扩大后才进入分母的 C/D）确认后切稳（事件 #41）。
- 因此“过后再看发布页已经没有阻挡”包含两个先后成立的事实：扩大阻挡在 M 的 #10 回执后消除
  （否则 #37 仍会 409）；切稳阻挡在 C/D 的 #11/#12 回执后消除（否则 #42 会 409）。
  值班简讯把这两段后续压缩成了“过后已无阻挡”。

---

## 5. 简讯歧义是怎么被拆开的

### 5.1 同毫秒簇的三种成功记录与碎片映射

T_INC 同毫秒库内有 3 笔 applied 回执（`findings.cluster.applied_receipts_at_cluster`）：

| 回执 seq | 端 | 领取/发布 | 版本 | 事件号 | 是否本轮 R2 冻结席 |
| --- | --- | --- | --- | --- | --- |
| 6 | `west-edge-02` (A) | offer #6 → release **2** | V2 #2 | #29 | 是（rank2 trial） |
| 7 | `north-core-02` (B) | offer #7 → release **2** | V2 #2 | #30 | 是（rank3 trial） |
| 9 | `east-late-01` (E) | offer #9 → release **1** | V1 #1《稳态 · 主采集窗口》 | #32 | **否：R2 无席位，且端在 R2 启动后才登记** |

三枚裸碎片没有关联键，时间戳又完全相同，所以简讯的两条「应用成功」在字面上可以映射到
3 笔回执中任意 2 笔（分析器 `candidate_bare_brief_mappings` 列出全部 3 个二元组合，
每个组合都“时间相容”）。这正是任务要求保留的歧义：**简讯既可能说本轮冻结端（α = #29+#30），
也可能把 E 的跨轮确认 #32 混进来（β 的各种组合）。**

### 5.2 用持久记录收敛到读法 α，并把 β 判定为“可理解的误混”而非拒绝成因

收敛依据是三组外键/名单事实，而不是时间戳：

1. **门槛口径**：拒绝快照与 409 把 scope 钉在发布 #2 的 trial 席位（required=3）。
   该集合是 `{M, A, B}`；簇内属于该集合且目标 release=2 的成功恰好是 #29、#30，
   与快照 `applied_seq 6/7` 一致；M 为 null。→ 拒绝那次缺的确认只能是 M/V2。
2. **混入项的身份**：E 的登记事件 #25（09:20）晚于 R2 启动事件 #24（09:05）；
   `seats` 表中不存在 `(release=2, node=east-late-01)` 行；其簇内回执绑定 offer #9，
   `offers.release=1`，而发布 #1 早在 07:38 就已 `release_stable`（事件 #21）。
   按 `targets.for_node`，试发期间无席位端的目标就是稳态 #1——E 在 09:30 的成功是
   **新登记端对旧稳态轮的正常领取应用**，对 R2 门槛没有任何权重（`rollout.status`
   只统计 `seats` 行）。
3. **顺序仲裁**：同毫秒 `at_ms` 无法排序，但 `events.id` 自增、`offers.seq`/`receipts.seq`
   外键顺序给出了簇内次序；复走 transcript 的交换号给出脚本回放中的请求次序。
   事件 #29–#32 的连续 id 与交换 #29–#32 一一对应，没有缺口或重排。

结论：**读法 α 是拒绝事件的真实因果 scope；读法 β 是简讯层面完全可能发生的归属混淆**
（值班汇总若只按毫秒时间戳聚合“应用成功”文案、不带 release/node，就会把 #32 并入同一条
值班叙述），但 β 中的任何组合都不能改变 409 所记录的 blockers。样本刻意让混入项与现场
同毫秒、同文案，使复走者必须走完上述回查才能区分。

### 5.3 另一个容易混的点：两个“已切稳”发布

发布 #1 与 #2 的 `stage` 终态都是 `stable`，发布列表/页面都会显示「已切稳」徽标。
区分“本轮”的钥匙是：简讯所述动作是**扩大（widen）被拒**，而 widen 只在 `stage='trial'`
时合法（`rollout.advance` 的阶段匹配，`rollout.py:61`）；样本中只有发布 #2 在 09:30 处于
trial（快照 `stage=trial, widened_ms=null`），发布 #1 当时已是 stable。加上
`channels.stable_release=2` 的最终指针与回执上的 `release` 外键，轮次不会认错。

---

## 6. 复走者的手工核查清单

在 `serve` 起的控制台或只读 SQLite 上执行（库为 WAL 模式，只读连接可直接打开）：

```sql
-- 1) 同毫秒事件簇（顺序以 id 为准，不要用 at_ms 排序）
SELECT id, at_ms, kind, detail FROM events
WHERE slug='r050-expand' AND at_ms=1794994200000 ORDER BY id;

-- 2) M 的领取件与回执绑定（注意 seq=8 无 receipt、seq=10 applied）
SELECT o.seq, o.release, o.state, o.issued_ms, o.expires_ms,
       rc.result AS receipt, rc.received_ms
FROM offers o LEFT JOIN receipts rc ON rc.seq = o.seq
WHERE o.slug='r050-expand' AND o.node='south-core-01' ORDER BY o.seq;

-- 3) 发布 #2 席位与当前 applied_seq（复刻 cohorts.status 子查询）
SELECT s.rank, s.node, s.trial, u.wire,
  (SELECT o.seq FROM offers o WHERE o.slug=s.slug AND o.node=s.node
     AND o.release=2 AND o.state='applied' ORDER BY o.seq DESC LIMIT 1) AS applied_seq
FROM seats s JOIN subscribers u ON u.slug=s.slug AND u.node=s.node
WHERE s.release=2 ORDER BY s.rank;

-- 4) 混入端 E 为何不在 R2 名单、其簇内回执属于哪一轮
SELECT o.seq, o.release, r.revision, o.state, rc.result, rc.received_ms
FROM offers o JOIN releases r ON r.id=o.release
LEFT JOIN receipts rc ON rc.seq=o.seq
WHERE o.slug='r050-expand' AND o.node='east-late-01' ORDER BY o.seq;
```

API 路径（密钥见 `evidence/demo-keys.json`，仅本机演示）：

```sh
curl -s http://127.0.0.1:8796/api/channels/r050-expand/releases/2 | python3 -m json.tool
curl -s http://127.0.0.1:8796/api/channels/r050-expand/events | python3 -m json.tool
curl -s -X POST http://127.0.0.1:8796/agents/r050-expand/south-core-01/pull \
  -H "Authorization: Bearer <demo-keys.json 中 south-core-01 的 key>" \
  -H 'Content-Type: application/json' -d '{}'
# 终态下返回 {"kind":"idle","reason":"current","release":2}，证明该端已与新稳态一致
```

---

## 7. 证据分级：这次能下到哪一级结论

按证据强度分三级。样本内由于额外保存了 transcript 与拒绝前快照，三个必答问题都达到
**L1/L2**；但本记录同时写明：若在真实值班排查中只有状态库与那条简讯，结论上限会下降。

### L1 — 持久记录可直接证明（样本内成立）

- 事件序列与毫秒戳：事件 #1–#43 的 `id/at_ms/kind/detail`；
- 外键绑定事实：每笔回执绑定的 `(seq, sha256)`、领取件所属 `release/revision/node`；
- 席位冻结名单与排名（可由哈希公式独立复算）；
- 终态：发布 #2 `stable`、`channels.stable_release=2`、无 open 领取件；
- 那次 409 的状态码、错误码与 blockers 文案（**来自复走 transcript #34，不是 events 表**）；
- 拒绝前门槛快照（transcript #33 / `release-2-at-rejection.json`）。

### L2 — 由记录重建的高置信推断

- 简讯 F1/F2 → 事件 #29/#30 的归属收敛：在“拒绝 scope = 发布 #2 trial 门槛”的前提下
  由快照、席位、回执绑定唯一确定；这是重建而非简讯直接载明。
- seq #8 在拒绝时刻为有效 open 件：其状态被改写为 `expired` 的唯一留痕是事件 #33
  （09:32:00，晚于 T_INC），结合 `expires_ms=09:31:50 > T_INC` 与无 receipts 行，可反推
  09:30 时它仍 open 且未过期。
- “现在的确认由 #10 回执补齐”的因果链：#10 回执事件 #35 → 5 秒后 #36 `release_wide`
  → C/D 回执 → #41 `release_stable`，与 transcript 的 200 响应逐笔对应。
- 读法 β 是简讯层面的真实歧义来源（同毫秒、无关联键、库内确有第三笔成功），
  但它不是拒绝的成因。

### L3 — 证据不足，不能下的结论（以及只有状态库时的结论上限）

1. **拒绝事件本身的服务端审计缺失（系统级取证缺口）**：Mantlecut 不把业务拒绝写入
   `events`，也不持久化 HTTP 访问/错误日志。若排查时没有本样本的 transcript/快照，
   仅凭 `state.sqlite3` 能下到的最强结论是：
   > “发布 #2 在 trial 阶段曾因 `south-core-01` 缺少针对版本 #2 的有效 applied 回执而
   > 无法扩大；该缺口后来由 seq #10 的回执消除，随后发布成功扩大并切稳。”
   但**那次被拒的确切毫秒时刻、409 原文与当时完整 blockers**无法从库内直接证明
   （门槛状态已被后续回执覆盖），只能依据 `release_wide` 等后续事件与领取时序反推。
2. **简讯的来源与完整性不可核验**：仓库内没有值班群导出的原始签名、发送者、日志系统
   溯源；`duty/` 下的简讯与碎片是样本预置的替身。因此不能断言真实世界中那条简讯的
   三枚碎片与本样本三笔记录一一对应，也不能排除现场还有未留存的第四、第五条记录。
3. **M 端未按时回执的原因不可知**：服务端只能证明回执未到达、旧件最终过期；
   代理未调度、应用失败、网络中断、人工操作等原因都没有端侧遥测可证。
4. **同毫秒内的物理先后不可由时间戳判定**：`at_ms` 同值只说明落在同一毫秒桶；
   顺序只能借用 `events.id` 自增与 seq 外键，且这反映的是服务端落账顺序，
   不等于代理侧真实发生顺序。
5. **样本的合成性质边界**：本样本证明“任务描述的表象可以由这组真实系统记录确定性地
   产生，并且复走者可以按本记录完整还原”；它是**取证方法与判读路径的样本**，
   不是对某条真实生产值班记录的事实认定。脚本时钟是编排值，不代表真实墙钟精度。

### 对值班/系统的改进建议（不在本次改动范围内）

- 在 `rollout.advance` 的门槛失败分支补一条持久审计事件（如
  `release_widen_rejected`，detail 含 `release/action/blockers/required/confirmed`），
  让“扩大被拒”与成功流转一样可沿事件号追查；
- 值班简讯/告警模板强制携带 `slug / release / revision / node / offer seq / event id`
  关联键，并在同毫秒聚合时保留各记录的事件号而非只留文案；
- 为 409 业务拒绝配置可留存的服务端访问日志或审计落盘路径；
- 领取件临近 `expires_ms` 时向运维台/端侧给出催领提示（本样本 seq #8 距过期仅 110 秒
  余量，而补救发生在过期后 10 秒）。

---

## 8. 复走与校验记录

- `python3 -m compileall -q mantlecut examples forensics`：通过。
- `python3 -m examples.walkthrough`（基线 15 个场景，真实 HTTP + 临时 SQLite）：
  全部 `通过`（agent-enroll … reopen），新增取证包未改动 `mantlecut/` 与 `examples/` 任何代码。
- `python3 -m forensics.r050_case verify`：在 `tempfile` 全新目录确定性重建，
  8 项取证断言全部 `[x]`，并对仓库内已提交样本目录再做一次只读分析，同样 8/8 通过，退出码 0。
- `python3 -m forensics.r050_case build`：产出本目录证据包；分析器 8 项检查全过
  （碎片三同毫秒、簇内三笔成功、409 留痕、缺失席位/版本、应追件 #8、补齐步骤 #10→事件#35→#36、
  跨轮混入 E/#9→R1、终态无阻挡且无 open 件）。
- 用 `forensics.r050_case serve` 起真实控制台冒烟：`/health=ready`；
  `GET /api/channels/r050-expand/releases/2` 返回 stage=stable、M `applied_seq=10`；
  用 `demo-keys.json` 中 M 的密钥调用 pull 返回 `idle/current release=2`；
  HTML 发布页渲染「已切稳」与 `south-core-01`。

> 若复走者重新执行 `build`，因脚本固定时钟、固定操作序列与全新自增序列，
> 事件号 / 领取 seq / 时间戳与本记录引用值一致；`findings.json.generated_at_utc`
> 为构建时刻，会变化，不影响案情 ID。
